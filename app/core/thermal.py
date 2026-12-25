"""Host temperature guard: CPU/GPU sensors, shared thermal lock and cooldown.

The backend process monitors the host it runs on.  All compute entry points
(Read/streaming, prepared chapters, model loading and the Audiobook pipeline)
call ``ThermalMonitor.checkpoint`` before starting a new work unit.  Missing or
stale readings are never treated as 0 °C; they block the checkpoint with a
visible reason instead.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import subprocess
import sys
import threading
import time

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

DEFAULT_TEMPERATURE_LIMIT = 87.0
RESUME_MARGIN = 20.0
TEMPERATURE_LIMIT_MIN = 30.0
TEMPERATURE_LIMIT_MAX = 110.0
DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_STABLE_SECONDS = 30.0
SENSOR_TIMEOUT_SECONDS = 6.0
CPU_PROBE_RETRY_SECONDS = 30.0
GPU_PROBE_RETRY_SECONDS = 30.0

STATE_OK = "ok"
STATE_PAUSED = "paused"
STATE_COOLING = "cooling"
STATE_SENSOR_ERROR = "sensor_error"
STATE_DISABLED = "disabled"
DISABLED_REASON = "Temperaturüberwachung deaktiviert"
PENDING_REASON = "Temperaturwerte werden ermittelt …"
INVALID_ENABLED_MESSAGE = "Ungültiger Wert für thermal_monitoring (true oder false erwartet)."

MIN_PLAUSIBLE_C = -20.0
MAX_PLAUSIBLE_C = 150.0


class ThermalError(RuntimeError):
    """Thermal wait failed or was cancelled."""


class ThermalCancelled(ThermalError):
    """Raised by checkpoint() when the cancel callable fires while waiting."""


def validate_temperature_limit(value) -> float:
    """Return a valid temperature limit in °C or raise ValueError."""
    if isinstance(value, bool) or value is None:
        raise ValueError(
            f"Ungültige Temperaturgrenze: Bitte eine Zahl zwischen "
            f"{TEMPERATURE_LIMIT_MIN:.0f} und {TEMPERATURE_LIMIT_MAX:.0f} °C eingeben."
        )
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"Ungültige Temperaturgrenze: Bitte eine Zahl zwischen "
            f"{TEMPERATURE_LIMIT_MIN:.0f} und {TEMPERATURE_LIMIT_MAX:.0f} °C eingeben."
        ) from None
    if not math.isfinite(number):
        raise ValueError(
            f"Ungültige Temperaturgrenze: Bitte eine Zahl zwischen "
            f"{TEMPERATURE_LIMIT_MIN:.0f} und {TEMPERATURE_LIMIT_MAX:.0f} °C eingeben."
        )
    if number < TEMPERATURE_LIMIT_MIN or number > TEMPERATURE_LIMIT_MAX:
        raise ValueError(
            f"Die Temperaturgrenze muss zwischen {TEMPERATURE_LIMIT_MIN:.0f} und "
            f"{TEMPERATURE_LIMIT_MAX:.0f} °C liegen."
        )
    return number


def _format_celsius(value: float) -> str:
    return f"{float(value):g}"


def _parse_temperature(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).strip().replace(",", ".")) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _plausible(value: float | None) -> float | None:
    if value is None or not (MIN_PLAUSIBLE_C <= value <= MAX_PLAUSIBLE_C):
        return None
    return value


def _gpu_sort_key(gpu_id: str):
    return (0, int(gpu_id)) if str(gpu_id).isdigit() else (1, str(gpu_id))


def _normalize_gpu_map(raw) -> dict[str, float | None]:
    """Normalise provider output to {id: temperature or None}; unknown values become None."""
    if not isinstance(raw, dict):
        return {}
    result: dict[str, float | None] = {}
    for key, value in raw.items():
        gpu_id = str(key).strip()
        if not gpu_id:
            continue
        result[gpu_id] = _plausible(_parse_temperature(value))
    return {gpu_id: result[gpu_id] for gpu_id in sorted(result, key=_gpu_sort_key)}


# -- sensor providers -----------------------------------------------------------

def parse_nvidia_temperature_output(text: str) -> dict[str, float | None]:
    """Parse ``nvidia-smi --query-gpu=index,temperature.gpu`` CSV lines."""
    result: dict[str, float | None] = {}
    for line in str(text or "").splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2:
            continue
        raw_index, raw_temp = parts[0], parts[1]
        if not raw_index.isdigit():
            continue
        gpu_id = str(int(raw_index))
        if gpu_id in result:
            continue
        result[gpu_id] = _plausible(_parse_temperature(raw_temp))
    return {gpu_id: result[gpu_id] for gpu_id in sorted(result, key=_gpu_sort_key)}


def _read_nvidia_temperatures() -> dict[str, float | None]:
    try:
        completed = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,temperature.gpu", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=SENSOR_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}
    if completed.returncode != 0:
        return {}
    return parse_nvidia_temperature_output(completed.stdout)


def _powershell(script: str) -> str | None:
    """Run a read-only sensor query with PowerShell, hidden and time-bounded."""
    if os.name != "nt":
        return None
    wrapped = "$ProgressPreference = 'SilentlyContinue'\n" + script
    try:
        encoded = base64.b64encode(wrapped.encode("utf-16-le")).decode("ascii")
        completed = subprocess.run(
            [
                "powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-EncodedCommand", encoded,
            ],
            capture_output=True,
            text=True,
            timeout=SENSOR_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if completed.returncode != 0:
        return None
    return (completed.stdout or "").strip()


_CPU_SENSOR_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$inv = [System.Globalization.CultureInfo]::InvariantCulture
foreach ($ns in @('root/LibreHardwareMonitor', 'root/OpenHardwareMonitor')) {
  try {
    $values = @(Get-CimInstance -Namespace $ns -ClassName Sensor -ErrorAction Stop | Where-Object {
      $_.SensorType -eq 'Temperature' -and $_.Value -ne $null -and (
        [string]$_.Identifier -match '^/(intelcpu|amdcpu|cpu)/' -or
        [string]$_.Name -match '^(CPU Package|CPU \(Tctl/Tdie\)|CPU Core Max|Core Max|Tctl|Tdie)'
      )
    } | ForEach-Object { [double]$_.Value })
    if ($values.Count -gt 0) {
      $max = ($values | Measure-Object -Maximum).Maximum
      [Console]::Out.WriteLine(([double]$max).ToString('R', $inv))
      exit 0
    }
  } catch {}
}
try {
  $zones = @(Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature -ErrorAction Stop |
    ForEach-Object { [double]$_.CurrentTemperature / 10.0 - 273.15 })
  if ($zones.Count -gt 0) {
    $max = ($zones | Measure-Object -Maximum).Maximum
    [Console]::Out.WriteLine(([double]$max).ToString('R', $inv))
    exit 0
  }
} catch {}
exit 1
"""

_GPU_LHM_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
foreach ($ns in @('root/LibreHardwareMonitor', 'root/OpenHardwareMonitor')) {
  try {
    $hardware = @(Get-CimInstance -Namespace $ns -ClassName Hardware -ErrorAction Stop | Where-Object {
      [string]$_.HardwareType -match 'Gpu' -or
      [string]$_.Name -match '(AMD|Radeon|Intel|Arc|NVIDIA|GeForce)'
    } | Sort-Object Identifier)
    if ($hardware.Count -gt 0) {
      $result = @()
      $allSensors = @(Get-CimInstance -Namespace $ns -ClassName Sensor -ErrorAction Stop)
      foreach ($hw in $hardware) {
        $values = @($allSensors | Where-Object {
          $_.Parent -eq $hw.Identifier -and $_.SensorType -eq 'Temperature' -and $_.Value -ne $null -and
          [string]$_.Name -match 'GPU (Core|Temperature|Hot ?Spot|Memory)'
        } | ForEach-Object { [double]$_.Value })
        if ($values.Count -gt 0) {
          $result += [math]::Round(($values | Measure-Object -Maximum).Maximum, 2)
        } else {
          $result += $null
        }
      }
      [Console]::Out.WriteLine((ConvertTo-Json -InputObject @($result) -Compress))
      exit 0
    }
  } catch {}
}
exit 1
"""

_CPU_PROBE_LOCK = threading.Lock()
_CPU_RETRY_AFTER = 0.0
_GPU_PROBE_LOCK = threading.Lock()
_GPU_RETRY_AFTER = 0.0


def _probe_cpu_temperature() -> float | None:
    output = _powershell(_CPU_SENSOR_SCRIPT)
    if not output:
        return None
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return None
    return _plausible(_parse_temperature(lines[-1]))


def read_cpu_temperature() -> float | None:
    """Hottest reliable CPU package/core via LHM/OHM WMI, else ACPI thermal zone."""
    global _CPU_RETRY_AFTER
    now = time.monotonic()
    with _CPU_PROBE_LOCK:
        if now < _CPU_RETRY_AFTER:
            return None
    value = _probe_cpu_temperature()
    with _CPU_PROBE_LOCK:
        _CPU_RETRY_AFTER = 0.0 if value is not None else time.monotonic() + CPU_PROBE_RETRY_SECONDS
    return value


def parse_lhm_gpu_output(output: str) -> dict[str, float | None]:
    """Parse the JSON array emitted by the LHM/OHM GPU sensor script."""
    lines = [line.strip() for line in str(output or "").splitlines() if line.strip()]
    if not lines:
        return {}
    try:
        data = json.loads(lines[-1])
    except ValueError:
        return {}
    if not isinstance(data, list):
        data = [data]
    return _normalize_gpu_map({str(index): value for index, value in enumerate(data)})


def _probe_lhm_gpu_temperatures() -> dict[str, float | None]:
    output = _powershell(_GPU_LHM_SCRIPT)
    if not output:
        return {}
    return parse_lhm_gpu_output(output)


def _read_lhm_gpu_temperatures() -> dict[str, float | None]:
    global _GPU_RETRY_AFTER
    now = time.monotonic()
    with _GPU_PROBE_LOCK:
        if now < _GPU_RETRY_AFTER:
            return {}
    values = _probe_lhm_gpu_temperatures()
    with _GPU_PROBE_LOCK:
        _GPU_RETRY_AFTER = 0.0 if values else time.monotonic() + GPU_PROBE_RETRY_SECONDS
    return values


def read_gpu_temperatures() -> dict[str, float | None]:
    """All detected GPU temperatures as {id: °C or None}; NVIDIA via nvidia-smi, else LHM/OHM."""
    nvidia = _read_nvidia_temperatures()
    if nvidia:
        return _normalize_gpu_map(nvidia)
    return _normalize_gpu_map(_read_lhm_gpu_temperatures())


# -- monitor / lock -------------------------------------------------------------

def _normalize_gpu_ids(gpu_ids) -> tuple[str, ...]:
    if gpu_ids is None:
        return ()
    if isinstance(gpu_ids, (str, int)):
        gpu_ids = (gpu_ids,)
    result: list[str] = []
    for value in gpu_ids:
        text = str(value).strip()
        if text and text not in result:
            result.append(text)
    return tuple(sorted(result, key=_gpu_sort_key))


def model_gpu_ids(model: dict) -> tuple[str, ...]:
    """GPUs involved when this engine runs (CPU-only engines require no GPU sensor)."""
    engine = str((model or {}).get("engine") or "")
    if engine == "qwen":
        return ("0",)
    if engine == "omnivoice":
        backend = str(os.environ.get("REALTTS_OMNIVOICE_BACKEND", "")).strip().lower()
        return () if backend == "cpu" else ("0",)
    return ()


class ThermalMonitor:
    """Single host-side sensor poller with shared thermal lock and cooldown."""

    def __init__(
        self,
        limit: float = DEFAULT_TEMPERATURE_LIMIT,
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        stable_seconds: float = DEFAULT_STABLE_SECONDS,
        resume_margin: float = RESUME_MARGIN,
        stale_seconds: float | None = None,
        cpu_reader=None,
        gpu_reader=None,
        clock=time.monotonic,
        start: bool = True,
        enabled: bool = True,
    ) -> None:
        if not isinstance(enabled, bool):
            raise ValueError(INVALID_ENABLED_MESSAGE)
        self._limit = validate_temperature_limit(limit)
        self._enabled = enabled
        self._started = bool(start)
        self._generation = 0
        self._awaiting_fresh = False
        self.poll_interval = max(0.02, float(poll_interval))
        self.stable_seconds = max(0.0, float(stable_seconds))
        self.resume_margin = float(resume_margin)
        stale = 3.0 * self.poll_interval if stale_seconds is None else float(stale_seconds)
        self.stale_seconds = max(stale, self.poll_interval * 2.0, 0.05)
        self._cpu_reader = cpu_reader or (lambda: read_cpu_temperature())
        self._gpu_reader = gpu_reader or (lambda: read_gpu_temperatures())
        self._clock = clock
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._cpu: float | None = None
        self._cpu_at: float | None = None
        self._gpus: dict[str, float | None] = {}
        self._gpus_at: float | None = None
        self._known_gpu_ids: list[str] = []
        self._locked = False
        self._locked_cpu = False
        self._cool_since: float | None = None
        self._state = STATE_DISABLED if not enabled else STATE_SENSOR_ERROR
        self._reason = DISABLED_REASON if not enabled else PENDING_REASON
        if start and self._enabled:
            self.start()

    # -- lifecycle -----------------------------------------------------------------
    def start(self) -> None:
        with self._cond:
            self._started = True
            if not self._enabled:
                return
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="thermal-monitor", daemon=True)
            self._thread.start()

    def shutdown(self, timeout: float = 1.0) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        with self._cond:
            if self._thread is not None and not self._thread.is_alive():
                self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._cond:
                while not self._stop.is_set() and not self._enabled:
                    self._cond.wait()
                if self._stop.is_set():
                    return
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001 - sensor failures must not kill the monitor
                logging.debug("Temperaturmessung fehlgeschlagen (%s)", type(exc).__name__)
            with self._cond:
                if self._stop.is_set():
                    return
                self._cond.wait(self.poll_interval)

    # -- reading / sampling --------------------------------------------------------
    def poll_once(self, now: float | None = None) -> None:
        """Read all sensors once and update lock state (also used by tests)."""
        with self._cond:
            if not self._enabled:
                return
            generation = self._generation
        try:
            cpu_value = self._cpu_reader()
        except Exception:  # noqa: BLE001 - missing sensor means blocked, never 0 °C
            cpu_value = None
        cpu = _plausible(_parse_temperature(cpu_value))
        try:
            gpu_raw = self._gpu_reader()
        except Exception:  # noqa: BLE001
            gpu_raw = {}
        gpus = _normalize_gpu_map(gpu_raw)
        with self._cond:
            if not self._enabled or generation != self._generation:
                return
            sample_at = self._clock() if now is None else float(now)
            self._cpu = cpu
            self._cpu_at = sample_at if cpu is not None else None
            self._gpus = gpus
            self._gpus_at = sample_at if gpus else None
            for gpu_id in gpus:
                if gpu_id not in self._known_gpu_ids:
                    self._known_gpu_ids.append(gpu_id)
            self._known_gpu_ids.sort(key=_gpu_sort_key)
            self._awaiting_fresh = False
            self._evaluate_locked(sample_at)
            self._cond.notify_all()

    def _fresh_cpu_locked(self, now: float) -> float | None:
        if self._cpu is None or self._cpu_at is None:
            return None
        if now - self._cpu_at > self.stale_seconds:
            return None
        return self._cpu

    def _fresh_gpus_locked(self, now: float) -> dict[str, float | None]:
        fresh_ok = self._gpus_at is not None and now - self._gpus_at <= self.stale_seconds
        result: dict[str, float | None] = {}
        for gpu_id in self._known_gpu_ids:
            value = self._gpus.get(gpu_id) if fresh_ok else None
            result[gpu_id] = value if value is not None else None
        return result

    # -- state machine -------------------------------------------------------------
    def _resume_limit_locked(self) -> float:
        return self._limit - self.resume_margin

    def _evaluate_locked(self, now: float) -> None:
        if not self._enabled:
            self._state = STATE_DISABLED
            self._reason = DISABLED_REASON
            return
        if self._awaiting_fresh:
            self._state = STATE_SENSOR_ERROR
            self._reason = PENDING_REASON
            return
        cpu = self._fresh_cpu_locked(now)
        gpu_values = self._fresh_gpus_locked(now)
        readings: list[tuple[str, float]] = []
        missing: list[str] = []
        if cpu is not None:
            readings.append(("CPU", cpu))
        for gpu_id in self._known_gpu_ids:
            value = gpu_values.get(gpu_id)
            if value is not None:
                readings.append((f"GPU {gpu_id}", value))
            else:
                missing.append(f"GPU-Sensor {gpu_id}")
        limit = self._limit
        resume = self._resume_limit_locked()
        hot = [(label, temp) for label, temp in readings if temp >= limit]
        if hot:
            if not self._locked:
                self._locked = True
                self._locked_cpu = any(label == "CPU" for label, _temp in hot)
            elif any(label == "CPU" for label, _temp in hot):
                self._locked_cpu = True
            self._cool_since = None
            self._state = STATE_PAUSED
            self._reason = "Pausiert – Temperatur: " + ", ".join(
                f"{label} {_format_celsius(temp)} °C ≥ {_format_celsius(limit)} °C"
                for label, temp in hot
            )
            return
        if self._locked:
            cooling_missing = list(missing)
            if self._locked_cpu and cpu is None:
                cooling_missing.insert(0, "CPU-Sensor")
            if cooling_missing:
                self._cool_since = None
                self._state = STATE_SENSOR_ERROR
                self._reason = (
                    "Pausiert – Temperatur: Abkühlung nicht messbar ("
                    + ", ".join(cooling_missing) + " nicht verfügbar)"
                )
                return
            too_warm = [(label, temp) for label, temp in readings if temp > resume]
            if too_warm:
                self._cool_since = None
                self._state = STATE_COOLING
                self._reason = (
                    "Pausiert – Temperatur: Abkühlung läuft ("
                    + ", ".join(
                        f"{label} {_format_celsius(temp)} °C > {_format_celsius(resume)} °C"
                        for label, temp in too_warm
                    )
                    + f"; Grenze {_format_celsius(limit)} °C)"
                )
                return
            if self._cool_since is None:
                self._cool_since = now
            elapsed = max(0.0, now - self._cool_since)
            if elapsed < self.stable_seconds:
                self._state = STATE_COOLING
                self._reason = (
                    f"Pausiert – Temperatur: Abkühlung {int(elapsed)}/"
                    f"{_format_celsius(self.stable_seconds)} s bei höchstens "
                    f"{_format_celsius(resume)} °C (Grenze {_format_celsius(limit)} °C)"
                )
                return
            self._locked = False
            self._locked_cpu = False
            self._cool_since = None
        self._cool_since = None
        if missing:
            self._state = STATE_SENSOR_ERROR
            self._reason = (
                "Sensorfehler: " + ", ".join(missing)
                + " nicht verfügbar – Start blockiert."
            )
        else:
            self._state = STATE_OK
            self._reason = ""

    def _blocking_reason_locked(self, now: float, required_gpus: tuple[str, ...]) -> str | None:
        if not self._enabled:
            return None
        self._evaluate_locked(now)
        if self._awaiting_fresh:
            return self._reason or PENDING_REASON
        if self._locked:
            return self._reason or "Pausiert – Temperatur"
        missing: list[str] = []
        gpu_values = self._fresh_gpus_locked(now)
        for gpu_id in required_gpus:
            if gpu_values.get(gpu_id) is None:
                missing.append(f"GPU-Sensor {gpu_id}")
        if missing:
            return (
                "Sensorfehler: " + ", ".join(missing)
                + " nicht verfügbar – Start blockiert."
            )
        return None

    # -- public API ----------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        with self._cond:
            return self._enabled

    def _reset_samples_locked(self) -> None:
        self._cpu = None
        self._cpu_at = None
        self._gpus = {}
        self._gpus_at = None
        self._known_gpu_ids = []
        self._locked = False
        self._locked_cpu = False
        self._cool_since = None

    def set_enabled(self, value) -> bool:
        if not isinstance(value, bool):
            raise ValueError(INVALID_ENABLED_MESSAGE)
        with self._cond:
            if value == self._enabled:
                return self._enabled
            self._enabled = value
            self._generation += 1
            self._reset_samples_locked()
            self._awaiting_fresh = value
            if value:
                self._state = STATE_SENSOR_ERROR
                self._reason = PENDING_REASON
                self._stop.clear()
            else:
                self._state = STATE_DISABLED
                self._reason = DISABLED_REASON
            should_start = value and self._started
            self._cond.notify_all()
        if should_start:
            self.start()
        return value

    @property
    def limit(self) -> float:
        with self._cond:
            return self._limit

    @property
    def resume_limit(self) -> float:
        with self._cond:
            return self._resume_limit_locked()

    def set_limit(self, value) -> float:
        new_limit = validate_temperature_limit(value)
        with self._cond:
            if abs(new_limit - self._limit) > 1e-9:
                self._limit = new_limit
                self._cool_since = None
                self._evaluate_locked(self._clock())
                self._cond.notify_all()
            return self._limit

    def snapshot(self) -> dict:
        with self._cond:
            if not self._enabled:
                return {
                    "cpu": None,
                    "gpus": {},
                    "state": STATE_DISABLED,
                    "reason": DISABLED_REASON,
                    "limit": float(self._limit),
                }
            now = self._clock()
            self._evaluate_locked(now)
            cpu = self._fresh_cpu_locked(now)
            gpu_values = self._fresh_gpus_locked(now)
            gpus = {
                gpu_id: (gpu_values.get(gpu_id) if gpu_values.get(gpu_id) is not None else None)
                for gpu_id in self._known_gpu_ids
            }
            return {
                "cpu": cpu,
                "gpus": gpus,
                "state": self._state,
                "reason": self._reason,
                "limit": float(self._limit),
            }

    def checkpoint(self, gpu_ids=(), cancelled=None) -> None:
        """Block until no thermal lock/sensor error applies; raise ThermalCancelled if cancelled.

        ``gpu_ids`` lists the GPUs involved in the next work unit; their sensors are
        required. The CPU sensor is optional and only pauses when it reports a value
        at or above the limit. ``cancelled`` is an optional callable checked while waiting.
        """
        required = _normalize_gpu_ids(gpu_ids)
        wait_timeout = min(0.2, max(0.02, self.poll_interval))
        while True:
            if cancelled is not None and cancelled():
                raise ThermalCancelled("Temperaturpause abgebrochen.")
            with self._cond:
                if not self._enabled:
                    return
                now = self._clock()
                reason = self._blocking_reason_locked(now, required)
                if reason is None:
                    return
                self._cond.wait(wait_timeout)
