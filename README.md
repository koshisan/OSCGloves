# OSCGloves

A VRChat-to-bHaptics bridge for haptic gloves.

## Features
- **VRChat Interaction**: Listens to OSC parameters (`/avatar/parameters/...`) from VRChat.
- **Haptic Feedback**: Triggers bHaptics tactile feedback for fingers and palm.
- **Configurable**: Define port and secrets in a local configuration file.
- **Auto-Start**: Can be configured to start listening automatically on launch.

## Setup

1.  **Install dependencies**:
    ```bash
    pip install -r requirements.txt
    ```

2.  **Configuration**:
    - Copy `config.example.json` to `config.json`.
    - Edit `config.json` and enter your bHaptics `app_id` and `api_key`.
    - (Optional) Adjust `osc_port` or set `auto_start` to `true`.

    > **Note:** `config.json` is ignored by Git to protect your secrets.

3.  **Run**:
    ```bash
    python main.py
    ```

## Usage
- Ensure bHaptics Player is running.
- Start `OSCGloves`.
- Enter VRChat and ensure OSC is enabled.
