import asyncio
import threading
import time
import logging
import json
import os
from queue import Queue, Empty

import tkinter as tk
from tkinter import ttk, messagebox

from pythonosc.dispatcher import Dispatcher
from pythonosc.osc_server import AsyncIOOSCUDPServer

import bhaptics_python


# Mapping aus VRChat-Parametern zu Handschuh / Motor
# device_index: 8 = Left Glove, 9 = Right Glove
# motor_index: 0-4 Finger, 5 = Back/Palm (Beispiel)
PARAM_TO_GLOVE = {
    "kOSC/HandR/FingerThumb":  (9, 0),
    "kOSC/HandR/FingerIndex":  (9, 1),
    "kOSC/HandR/FingerMiddle": (9, 2),
    "kOSC/HandR/FingerRing":   (9, 3),
    "kOSC/HandR/FingerLittle": (9, 4),
    "kOSC/HandR/Back":         (9, 5),

    "kOSC/HandL/FingerThumb":  (8, 0),
    "kOSC/HandL/FingerIndex":  (8, 1),
    "kOSC/HandL/FingerMiddle": (8, 2),
    "kOSC/HandL/FingerRing":   (8, 3),
    "kOSC/HandL/FingerLittle": (8, 4),
    "kOSC/HandL/Back":         (8, 5),
}

# Reihenfolge + Labels für die 12 GUI-Anzeigen
DISPLAY_PARAMS = [
    ("kOSC/HandL/FingerThumb",  "L Thumb"),
    ("kOSC/HandL/FingerIndex",  "L Index"),
    ("kOSC/HandL/FingerMiddle", "L Middle"),
    ("kOSC/HandL/FingerRing",   "L Ring"),
    ("kOSC/HandL/FingerLittle", "L Little"),
    ("kOSC/HandL/Back",         "L Back"),
    ("kOSC/HandR/FingerThumb",  "R Thumb"),
    ("kOSC/HandR/FingerIndex",  "R Index"),
    ("kOSC/HandR/FingerMiddle", "R Middle"),
    ("kOSC/HandR/FingerRing",   "R Ring"),
    ("kOSC/HandR/FingerLittle", "R Little"),
    ("kOSC/HandR/Back",         "R Back"),
]

class ConfigManager:
    CONFIG_FILE = "config.json"

    @staticmethod
    def load_config():
        # Resolve absolute path relative to this script
        base_dir = os.path.dirname(os.path.abspath(__file__))
        config_path = os.path.join(base_dir, ConfigManager.CONFIG_FILE)

        if not os.path.exists(config_path):
            print(f"Config file not found at: {config_path}")
            return None
        try:
            # Use utf-8-sig to handle optional BOM (common on Windows)
            with open(config_path, "r", encoding="utf-8-sig") as f:
                return json.load(f)
        except Exception as e:
            print(f"Error loading config from {config_path}: {e!r}")
            return None

    @staticmethod
    def save_config(config_data):
        try:
            with open(ConfigManager.CONFIG_FILE, "w") as f:
                json.dump(config_data, f, indent=4)
        except Exception as e:
            print(f"Error saving config: {e}")

class OSCToHapticsBridge:
    """
    Läuft in eigenem Thread mit eigenem asyncio-Eventloop.
    Hört OSC und triggert bHaptics-Handschuhe.
    """

    def __init__(self, port: int, app_id: str, api_key: str, app_name: str, log_fn, status_fn, value_fn=None):
        self.port = port
        self.app_id = app_id
        self.api_key = api_key
        self.app_name = app_name
        self.log = log_fn          # thread-safe Logging-Funktion (-> Queue)
        self.status = status_fn    # thread-safe Status-Funktion (-> Queue)
        self.value_cb = value_fn   # thread-safe Callback für Float-Anzeigen

        self.loop = None
        self.thread = None
        self.running = threading.Event()
        self.transport = None
        self.initialized = False
        self.last_msg_time = 0.0
        self._shutting_down = False

        # Zustand pro Parameter
        self.last_value = {}       # param -> float
        self.last_time = {}        # param -> timestamp
        self.contact_state = {}    # param -> bool (>= threshold)
        self.current_values = {}   # param -> float (für Hold-Loop)

        # Unknown-Parameter nur einmal loggen
        self.unknown_parameters = set()

        # Tuning-Parameter
        self.CONTACT_THRESHOLD = 0.5   # ab hier gilt: Kontakt vorhanden
        self.HOLD_THRESHOLD = 0.95     # fast 1.0 => „voller Kontakt“ für Dauerfeedback
        self.HOLD_INTERVAL = 0.25      # Sekunden zwischen Hold-Pulsen

        # Impact-Tuning
        self.SPEED_MIN = 0.5           # darunter = praktisch „sanft“
        self.SPEED_MAX = 10.0          # darüber saturiert
        self.IMPACT_MIN = 20           # minimaler Impact (bei sehr sanft)
        self.IMPACT_MAX = 100          # maximaler Impact (bei sehr schnell)

    def start(self):
        if self.thread and self.thread.is_alive():
            self.log("Bridge already running")
            return
        self.running.set()
        self.thread = threading.Thread(target=self._thread_main, daemon=True)
        self.thread.start()
        self.log(f"Starting bridge on UDP/OSC port {self.port} ...")

    def stop(self):
        # Flag runter, Loop fällt aus der while-Schleife
        self.running.clear()
        self.log("Stop requested")

    def _thread_main(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._run())
        finally:
            self.loop.close()
            self.log("Bridge thread stopped")

    async def _run(self):
        # bHaptics initialisieren
        self.status("Initializing bHaptics ...")
        self.log("Initializing bHaptics SDK ...")
        
        # Check if credentials are placeholders
        if not self.app_id or not self.api_key:
             self.log("ERROR: Missing App ID or API Key in configuration.")
             self.status("Config Error")
             return

        try:
            result = await bhaptics_python.registry_and_initialize(self.app_id, self.api_key, self.app_name)
            self.log(f"bHaptics init result: {result}")
            self.initialized = True
            self.status("bHaptics connected")
        except Exception as e:
             self.log(f"Failed to initialize bHaptics: {e}")
             self.status("Init Failed")
             return

        # OSC-Dispatcher aufbauen
        dispatcher = Dispatcher()
        dispatcher.map("/avatar/parameters/*", self._osc_handler)

        self.log(f"Creating AsyncIOOSCUDPServer on port {self.port}")
        try:
            server = AsyncIOOSCUDPServer(("0.0.0.0", self.port), dispatcher, self.loop)
            self.transport, _ = await server.create_serve_endpoint()
        except OSError as e:
            self.log(f"Error binding to port {self.port}: {e}")
            self.status("Port Error")
            return


        # Hold-Haptik Loop starten
        self.loop.create_task(self._hold_loop())

        self.status(f"Listening on port {self.port}")
        self.log("Bridge running - waiting for OSC packets from VRChat")

        try:
            while self.running.is_set():
                await asyncio.sleep(0.1)
        finally:
            await self._shutdown_internal()

    async def _shutdown_internal(self):
        if self._shutting_down:
            return
        self._shutting_down = True

        self.status("Shutting down ...")
        if self.transport is not None:
            self.transport.close()
            self.transport = None
            self.log("OSC server stopped")
        if self.initialized:
            try:
                await bhaptics_python.stop_all()
            except Exception as e:
                self.log(f"Error in stop_all: {e!r}")
            try:
                await bhaptics_python.close()
            except Exception as e:
                self.log(f"Error in bhaptics close: {e!r}")
            self.log("bHaptics connection closed")
        self.status("Stopped")

    # Callback ist synchron, läuft im asyncio-Thread
    def _osc_handler(self, address, *args):
        now = time.time()
        self.last_msg_time = now
        value = float(args[0]) if args else 0.0

        # Parametername nach /avatar/parameters/ extrahieren
        try:
            _, param = address.split("/avatar/parameters/", 1)
        except ValueError:
            if address not in self.unknown_parameters:
                self.unknown_parameters.add(address)
                self.log(f"Unexpected address format (first seen): {address}")
            return

        value_clamped = max(0.0, min(1.0, value))

        # GUI Float-Anzeige aktualisieren
        if self.value_cb is not None:
            self.value_cb(param, value_clamped)

        # Wert im aktuellen Zustand speichern (für Hold-Loop)
        self.current_values[param] = value_clamped

        # Mapping bekannt?
        if param not in PARAM_TO_GLOVE:
            if param not in self.unknown_parameters:
                self.unknown_parameters.add(param)
                self.log(f"Unknown parameter (first seen): {param}")
            return

        # Impact-Logik: Rising Edge + Speed
        prev_val = self.last_value.get(param, value_clamped)
        prev_time = self.last_time.get(param, now)
        prev_contact = self.contact_state.get(param, False)

        self.last_value[param] = value_clamped
        self.last_time[param] = now

        contact_now = value_clamped >= self.CONTACT_THRESHOLD
        self.contact_state[param] = contact_now

        # Rising Edge: kein Kontakt -> Kontakt
        if contact_now and not prev_contact:
            dv = value_clamped - prev_val
            dt = now - prev_time
            speed = dv / dt if dt > 0 else 0.0
            if speed < 0:
                speed = 0.0
            self._on_contact_start(param, value_clamped, speed)

        # Falling Edge: Kontakt -> kein Kontakt (optional Release)
        if not contact_now and prev_contact:
            self._on_contact_end(param, prev_val)

    def _on_contact_start(self, param: str, value: float, speed: float):
        device_index, motor_index = PARAM_TO_GLOVE.get(param, (None, None))
        if device_index is None:
            return

        # Speed normalisieren auf 0..1 mit MIN/MAX + quadratischer Kurve
        if speed <= self.SPEED_MIN:
            speed_norm = 0.0
        else:
            raw = (speed - self.SPEED_MIN) / (self.SPEED_MAX - self.SPEED_MIN)
            if raw < 0.0:
                raw = 0.0
            if raw > 1.0:
                raw = 1.0
            speed_norm = raw * raw  # quadratisch für mehr Kontrast

        intensity_f = self.IMPACT_MIN + (self.IMPACT_MAX - self.IMPACT_MIN) * speed_norm
        intensity = int(round(intensity_f))
        if intensity < self.IMPACT_MIN:
            intensity = self.IMPACT_MIN
        if intensity > self.IMPACT_MAX:
            intensity = self.IMPACT_MAX

        motors = [0] * 6
        playtimes = [0] * 6
        shapes = [0] * 6

        motors[motor_index] = intensity
        playtimes[motor_index] = 120  # kurzer, knackiger Hit
        shapes[motor_index] = 2       # Pulse

        self.log(
            f"Contact START on {param}: value={value:.3f}, speed={speed:.3f}, "
            f"intensity={intensity}"
        )
        if not self.initialized:
            self.log("bHaptics not initialized yet, ignoring impact haptic")
            return

        asyncio.create_task(
            self._play_glove(device_index, motors, playtimes, shapes)
        )

    def _on_contact_end(self, param: str, prev_value: float):
        # Optional kleiner Release-Effekt
        device_index, motor_index = PARAM_TO_GLOVE.get(param, (None, None))
        if device_index is None:
            return

        intensity = 30  # sanfteres Loslassen
        motors = [0] * 6
        playtimes = [0] * 6
        shapes = [0] * 6

        motors[motor_index] = intensity
        playtimes[motor_index] = 80
        shapes[motor_index] = 1    # softer

        self.log(f"Contact END on {param}")
        if not self.initialized:
            self.log("bHaptics not initialized yet, ignoring release haptic")
            return

        asyncio.create_task(
            self._play_glove(device_index, motors, playtimes, shapes)
        )

    async def _hold_loop(self):
        """
        Läuft parallel, schaut regelmäßig in current_values
        und baut daraus sanftes Dauerfeedback pro Handschuh.
        """
        while self.running.is_set():
            if not self.initialized:
                await asyncio.sleep(0.1)
                continue

            gloves = {
                8: {
                    "motors": [0] * 6,
                    "playtimes": [0] * 6,
                    "shapes": [0] * 6,
                },
                9: {
                    "motors": [0] * 6,
                    "playtimes": [0] * 6,
                    "shapes": [0] * 6,
                },
            }

            for param, value in list(self.current_values.items()):
                if value < self.HOLD_THRESHOLD:
                    continue

                device_index, motor_index = PARAM_TO_GLOVE.get(param, (None, None))
                if device_index is None:
                    continue

                g = gloves.get(device_index)
                if g is None:
                    continue

                hold_intensity = 25  # weiches Dauerfeedback

                if hold_intensity > g["motors"][motor_index]:
                    g["motors"][motor_index] = hold_intensity
                    g["playtimes"][motor_index] = 180
                    g["shapes"][motor_index] = 1  # weicherer Modus

            for device_index, data in gloves.items():
                motors = data["motors"]
                if any(motors):
                    try:
                        await bhaptics_python.play_glove(
                            device_index,
                            motors,
                            data["playtimes"],
                            data["shapes"],
                            0,
                        )
                    except Exception as e:
                        self.log(
                            f"Error in hold loop play_glove "
                            f"(device {device_index}): {e!r}"
                        )

            await asyncio.sleep(self.HOLD_INTERVAL)

    async def _play_glove(self, device_index, motors, playtimes, shapes):
        try:
            await bhaptics_python.play_glove(device_index, motors, playtimes, shapes, 0)
        except Exception as e:
            self.log(f"Error in play_glove: {e!r}")

    # --- Test-Pattern API ---

    def trigger_test_pattern(self):
        if not self.initialized or not self.loop:
            self.log("Cannot run test: bridge not initialized yet")
            return
        if self._shutting_down:
            self.log("Cannot run test: bridge is shutting down")
            return
        self.log("Triggering test pattern on both gloves")
        asyncio.run_coroutine_threadsafe(self._test_pattern(), self.loop)

    async def _test_pattern(self):
        try:
            motors = [80] * 6
            playtimes = [500] * 6
            shapes = [2] * 6

            await bhaptics_python.play_glove(8, motors, playtimes, shapes, 0)
            await asyncio.sleep(0.1)
            await bhaptics_python.play_glove(9, motors, playtimes, shapes, 0)
        except Exception as e:
            self.log(f"Error in test pattern: {e!r}")


class AppGUI:
    """
    Kleine Tkinter-GUI:
    - Port-Feld
    - Start/Stop
    - Testbutton
    - 12 Float-Anzeigen (6 pro Hand)
    - Statuszeile
    - Log-Textfeld
    """

    def __init__(self, root):
        self.root = root
        self.root.title("VRChat → bHaptics Gloves Bridge")

        self.log_queue = Queue()
        self.value_queue = Queue()
        logging.basicConfig(level=logging.DEBUG)

        self.bridge = None
        self.config = ConfigManager.load_config() or {}

        # Default config values if missing
        self.app_id = self.config.get("app_id", "")
        self.api_key = self.config.get("api_key", "")
        self.app_name = self.config.get("app_name", "OSCGloves")
        
        self.value_vars = {param: tk.StringVar(value="0.000") for param, _ in DISPLAY_PARAMS}

        self._build_widgets()
        self._setup_timers()
        
        # Check config
        if not self.app_id or not self.api_key:
            self._log("WARNING: App ID or API Key missing in config.json")
            messagebox.showwarning("Configuration Missing", "App ID or API Key is missing in config.json. Please configure them.")

        # Auto start
        if self.config.get("auto_start", False):
            self.root.after(500, self.on_start)

    def _build_widgets(self):
        main = ttk.Frame(self.root, padding=8)
        main.grid(row=0, column=0, sticky="nsew")

        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(4, weight=1)

        port_frame = ttk.Frame(main)
        port_frame.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(port_frame, text="OSC Port:").grid(row=0, column=0, sticky="w")
        
        default_port = str(self.config.get("osc_port", "9000"))
        self.port_var = tk.StringVar(value=default_port)
        
        self.port_entry = ttk.Entry(port_frame, textvariable=self.port_var, width=8)
        self.port_entry.grid(row=0, column=1, padx=(4, 8))
        port_frame.columnconfigure(2, weight=1)

        self.status_var = tk.StringVar(value="Stopped")
        self.status_label = ttk.Label(main, textvariable=self.status_var)
        self.status_label.grid(row=1, column=0, sticky="w")

        btn_frame = ttk.Frame(main)
        btn_frame.grid(row=2, column=0, sticky="w", pady=(4, 4))
        self.start_btn = ttk.Button(btn_frame, text="Start", command=self.on_start)
        self.start_btn.grid(row=0, column=0, padx=(0, 4))
        self.stop_btn = ttk.Button(btn_frame, text="Stop", command=self.on_stop, state="disabled")
        self.stop_btn.grid(row=0, column=1)
        self.test_btn = ttk.Button(btn_frame, text="Test Pulse", command=self.on_test, state="disabled")
        self.test_btn.grid(row=0, column=2, padx=(8, 0))

        values_frame = ttk.LabelFrame(main, text="Contact Values")
        values_frame.grid(row=3, column=0, sticky="ew", pady=(4, 4))
        for idx, (param, label) in enumerate(DISPLAY_PARAMS):
            row = idx // 6
            col = idx % 6
            cell = ttk.Frame(values_frame, padding=(2, 2))
            cell.grid(row=row, column=col, padx=2, pady=2, sticky="w")
            ttk.Label(cell, text=label).grid(row=0, column=0, sticky="w")
            ttk.Label(cell, textvariable=self.value_vars[param], width=6).grid(row=1, column=0, sticky="w")

        log_frame = ttk.Frame(main)
        log_frame.grid(row=4, column=0, sticky="nsew")
        self.log_text = tk.Text(log_frame, height=14, wrap="none", state="disabled")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.log_text["yscrollcommand"] = scrollbar.set
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

    def _setup_timers(self):
        self.root.after(100, self._poll_queues)

    def on_start(self):
        try:
            port = int(self.port_var.get())
        except ValueError:
            self._log("Invalid port number")
            return

        if self.bridge is not None:
            self._log("Bridge already exists, stopping old instance")
            self.bridge.stop()
        
        # Update config with current port
        self.config["osc_port"] = port
        ConfigManager.save_config(self.config)

        self.bridge = OSCToHapticsBridge(
            port=port,
            app_id=self.app_id,
            api_key=self.api_key,
            app_name=self.app_name,
            log_fn=self._log_from_thread,
            status_fn=self._status_from_thread,
            value_fn=self._value_from_thread,
        )
        self.bridge.start()
        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.test_btn.config(state="normal")

    def on_stop(self):
        if self.bridge:
            self.bridge.stop()
        self.start_btn.config(state="normal")
        self.stop_btn.config(state="disabled")
        self.test_btn.config(state="disabled")

    def on_test(self):
        if self.bridge:
            self.bridge.trigger_test_pattern()
        else:
            self._log("Bridge not running, cannot send test pulse")

    def _log_from_thread(self, msg: str):
        self.log_queue.put(msg)

    def _status_from_thread(self, msg: str):
        self.log_queue.put(f"[STATUS] {msg}")

    def _value_from_thread(self, param: str, value: float):
        self.value_queue.put((param, value))

    def _poll_queues(self):
        try:
            while True:
                msg = self.log_queue.get_nowait()
                self._log(msg)
        except Empty:
            pass

        try:
            while True:
                param, value = self.value_queue.get_nowait()
                var = self.value_vars.get(param)
                if var is not None:
                    var.set(f"{value:.3f}")
        except Empty:
            pass

        self.root.after(100, self._poll_queues)

    def _log(self, msg: str):
        timestamp = time.strftime("%H:%M:%S")
        full = f"[{timestamp}] {msg}\n"
        print(full, end="")
        self.log_text.config(state="normal")
        self.log_text.insert("end", full)
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    @property
    def status(self):
        return self.status_var.get()

    @status.setter
    def status(self, value):
        self.status_var.set(value)


if __name__ == "__main__":
    root = tk.Tk()
    app = AppGUI(root)
    root.mainloop()
