/* Optional dashboard card for the Vector expert motor services. */
const PULSE_SECONDS = 0.2;
const WHEEL_SPEED = 50;
const JOYSTICK_DEAD_ZONE = 0.12;
const ARM_SPEED = 1;

const DIRECTIONS = {
  ArrowUp: [0, -1],
  ArrowDown: [0, 1],
  ArrowLeft: [-1, 0],
  ArrowRight: [1, 0],
};

const ARM_COMMANDS = {
  head_up: { service: "move_head", data: { speed_rad_per_sec: ARM_SPEED } },
  head_down: { service: "move_head", data: { speed_rad_per_sec: -ARM_SPEED } },
  lift_up: { service: "move_lift", data: { speed_rad_per_sec: ARM_SPEED } },
  lift_down: { service: "move_lift", data: { speed_rad_per_sec: -ARM_SPEED } },
};

function wheelCommand(x, y) {
  if (Math.hypot(x, y) < JOYSTICK_DEAD_ZONE) return null;
  const left = -y + x;
  const right = -y - x;
  const scale = WHEEL_SPEED / Math.max(1, Math.abs(left), Math.abs(right));
  return {
    service: "drive_wheels",
    data: {
      left_wheel_mmps: Math.round(left * scale),
      right_wheel_mmps: Math.round(right * scale),
    },
  };
}

class VectorControlCard extends HTMLElement {
  constructor() {
    super();
    this._hold = null;
    this._pulsePending = false;
    this._stops = new Set();
    this.attachShadow({ mode: "open" });
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        ha-card { display: block; }
        .controls { padding: 16px; text-align: center; }
        h1 { font-size: 1.25rem; margin: 0 0 12px; }
        .warning { color: var(--warning-color, #b45309); margin: 0 0 16px; }
        .pad {
          position: relative; margin: 0 auto 16px; width: min(100%, 14rem);
          aspect-ratio: 1; box-sizing: border-box; border-radius: 50%;
          border: 2px solid var(--divider-color, #aeb8bf);
          background: var(--secondary-background-color, #edf0f3);
          touch-action: none; user-select: none; cursor: grab;
        }
        .pad:active { cursor: grabbing; }
        .pad[aria-disabled="true"] { opacity: .5; cursor: not-allowed; }
        .arrow { position: absolute; pointer-events: none; font-size: 1.35rem; }
        .up { top: 5%; left: 50%; transform: translateX(-50%); }
        .down { bottom: 5%; left: 50%; transform: translateX(-50%); }
        .left { left: 5%; top: 50%; transform: translateY(-50%); }
        .right { right: 5%; top: 50%; transform: translateY(-50%); }
        .knob {
          position: absolute; width: 34%; aspect-ratio: 1; border-radius: 50%;
          left: 50%; top: 50%; transform: translate(-50%, -50%);
          background: var(--primary-color, #4a789b); opacity: .88;
          pointer-events: none;
        }
        .arms { display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; }
        button {
          border: 1px solid var(--divider-color, #aeb8bf); border-radius: 8px;
          min-height: 48px; font: inherit; color: var(--primary-text-color, #222);
          background: var(--card-background-color, white); touch-action: none;
          user-select: none; cursor: pointer;
        }
        button:disabled { opacity: .5; cursor: not-allowed; }
        .stop { width: 100%; margin-top: 12px; color: white; background: #b91c1c; }
        .status { min-height: 2.5em; margin: 12px 0 0; }
      </style>
      <ha-card>
        <div class="controls">
          <h1>Vector control</h1>
          <p class="warning">Use on a clear floor, under supervision, away from edges, pets and obstacles.</p>
          <div class="pad" data-motion="wheels" tabindex="0" role="group"
               aria-label="Wheel joystick. Press and hold to drive, or hold an arrow key.">
            <span class="arrow up" aria-hidden="true">↑</span>
            <span class="arrow down" aria-hidden="true">↓</span>
            <span class="arrow left" aria-hidden="true">←</span>
            <span class="arrow right" aria-hidden="true">→</span>
            <span class="knob" aria-hidden="true"></span>
          </div>
          <div class="arms">
            <button type="button" data-motion="head_up">Head ↑</button>
            <button type="button" data-motion="head_down">Head ↓</button>
            <button type="button" data-motion="lift_up">Lift ↑</button>
            <button type="button" data-motion="lift_down">Lift ↓</button>
          </div>
          <button type="button" class="stop">Stop all motors</button>
          <p class="status" role="status" aria-live="polite">Loading Vector services…</p>
        </div>
      </ha-card>`;
    this._pad = this.shadowRoot.querySelector(".pad");
    this._knob = this.shadowRoot.querySelector(".knob");
    this._status = this.shadowRoot.querySelector(".status");
    this._motionControls = [...this.shadowRoot.querySelectorAll("[data-motion]")];
    this._stopButton = this.shadowRoot.querySelector(".stop");
    for (const control of this._motionControls) {
      control.addEventListener("pointerdown", (event) => this._pointerDown(event));
      control.addEventListener("pointermove", (event) => this._pointerMove(event));
      control.addEventListener("lostpointercapture", (event) => this._pointerEnd(event));
      control.addEventListener("keydown", (event) => this._keyDown(event));
      control.addEventListener("blur", () => {
        if (this._hold?.control === control) this._endHold();
      });
      control.addEventListener("contextmenu", (event) => event.preventDefault());
    }
    this._stopButton.addEventListener("click", () => {
      if (this._hold) this._endHold();
      else this._requestStop(this._deviceId, this._hass, true);
    });
    this._onPointerEnd = (event) => this._pointerEnd(event);
    this._onKeyUp = (event) => {
      if (this._hold?.key === event.key) this._endHold();
    };
    this._onBlur = () => this._endHold();
    this._onVisibility = () => {
      if (document.hidden) this._endHold();
    };
  }

  connectedCallback() {
    window.addEventListener("pointerup", this._onPointerEnd, true);
    window.addEventListener("pointercancel", this._onPointerEnd, true);
    window.addEventListener("keyup", this._onKeyUp, true);
    window.addEventListener("blur", this._onBlur);
    window.addEventListener("pagehide", this._onBlur);
    document.addEventListener("visibilitychange", this._onVisibility);
    this._updateAvailability();
  }

  disconnectedCallback() {
    this._endHold();
    window.removeEventListener("pointerup", this._onPointerEnd, true);
    window.removeEventListener("pointercancel", this._onPointerEnd, true);
    window.removeEventListener("keyup", this._onKeyUp, true);
    window.removeEventListener("blur", this._onBlur);
    window.removeEventListener("pagehide", this._onBlur);
    document.removeEventListener("visibilitychange", this._onVisibility);
  }

  setConfig(config) {
    this._endHold();
    if (typeof config.device_id !== "string" || !config.device_id.trim()) {
      this._deviceId = undefined;
      this._updateAvailability();
      throw new Error("Vector control requires a device_id.");
    }
    this._deviceId = config.device_id.trim();
    this._updateAvailability();
  }

  set hass(hass) {
    this._hass = hass;
    if (this._hold && !this._canMove(this._hold)) this._endHold();
    this._updateAvailability();
  }

  getCardSize() {
    return 7;
  }

  _updateAvailability() {
    const services = this._hass?.services?.vector;
    const available = Boolean(this._deviceId && this._hass?.connected !== false && services?.stop_all_motors);
    for (const control of this._motionControls) {
      const service = control === this._pad ? "drive_wheels" : ARM_COMMANDS[control.dataset.motion].service;
      const enabled = available && Boolean(services?.[service]);
      control.setAttribute("aria-disabled", String(!enabled));
      if (control !== this._pad) control.disabled = !enabled;
    }
    this._stopButton.disabled = !available;
    if (!available && !this._hold && !this._stops.size &&
        !this._status.textContent.includes("Check Vector immediately")) {
      this._status.textContent = "Enable expert motor control in Vector’s integration options.";
    } else if (available && (this._status.textContent.startsWith("Enable expert") ||
        this._status.textContent.startsWith("Loading"))) {
      this._status.textContent = "Press and hold a control to move. Release to stop.";
    }
  }

  _canMove(hold) {
    const service = hold.control === this._pad ? "drive_wheels" : ARM_COMMANDS[hold.control.dataset.motion].service;
    return this.isConnected && !document.hidden && this._deviceId === hold.deviceId &&
      this._hass?.connected !== false && Boolean(this._hass?.services?.vector?.stop_all_motors) &&
      Boolean(this._hass?.services?.vector?.[service]);
  }

  _beginHold(control, input) {
    if (this._hold || this._pulsePending || this._stops.size) return false;
    const hold = { control, deviceId: this._deviceId, hass: this._hass, command: null, ...input };
    if (!this._canMove(hold)) return false;
    this._hold = hold;
    this._status.textContent = "Release to stop.";
    return true;
  }

  _pointerDown(event) {
    if (!event.isPrimary || event.button !== 0) return;
    const control = event.currentTarget;
    if (!this._beginHold(control, { pointerId: event.pointerId })) return;
    event.preventDefault();
    try {
      control.setPointerCapture(event.pointerId);
    } catch {
      this._endHold();
      return;
    }
    if (control === this._pad) this._updateJoystick(event);
    else this._hold.command = ARM_COMMANDS[control.dataset.motion];
    this._kick();
  }

  _pointerMove(event) {
    if (this._hold?.pointerId !== event.pointerId) return;
    if (event.pointerType === "mouse" && !(event.buttons & 1)) {
      this._endHold();
      return;
    }
    if (this._hold.control !== this._pad) return;
    this._updateJoystick(event);
    this._kick();
  }

  _pointerEnd(event) {
    if (this._hold?.pointerId === event.pointerId) this._endHold();
  }

  _updateJoystick(event) {
    const rect = this._pad.getBoundingClientRect();
    if (!rect.width || !rect.height) {
      this._endHold();
      return;
    }
    const rawX = ((event.clientX - rect.left) / rect.width) * 2 - 1;
    const rawY = ((event.clientY - rect.top) / rect.height) * 2 - 1;
    const divisor = Math.max(1, Math.hypot(rawX, rawY));
    const x = rawX / divisor;
    const y = rawY / divisor;
    const hadCommand = this._hold.command !== null;
    this._hold.command = wheelCommand(x, y);
    this._placeKnob(x, y);
    if (hadCommand && !this._hold.command) {
      this._requestStop(this._hold.deviceId, this._hold.hass);
    }
  }

  _placeKnob(x, y) {
    this._knob.style.left = `${50 + x * 30}%`;
    this._knob.style.top = `${50 + y * 30}%`;
  }

  _keyDown(event) {
    const control = event.currentTarget;
    const direction = Object.hasOwn(DIRECTIONS, event.key) ? DIRECTIONS[event.key] : null;
    if (control === this._pad ? !direction : !["Enter", " "].includes(event.key)) return;
    event.preventDefault();
    if (event.repeat || !this._beginHold(control, { key: event.key })) return;
    if (control === this._pad) {
      this._hold.command = wheelCommand(...direction);
      this._placeKnob(...direction);
    } else {
      this._hold.command = ARM_COMMANDS[control.dataset.motion];
    }
    this._kick();
  }

  _kick() {
    const hold = this._hold;
    if (!hold || this._pulsePending || this._stops.size) return;
    if (!this._canMove(hold) || (hold.pointerId !== undefined &&
        !hold.control.hasPointerCapture(hold.pointerId))) {
      this._endHold();
      return;
    }
    if (hold.command) void this._pulse(hold);
  }

  async _pulse(hold) {
    this._pulsePending = true;
    const started = performance.now();
    try {
      const command = hold.command;
      await this._hass.callService("vector", command.service, {
        device_id: hold.deviceId,
        ...command.data,
        duration: PULSE_SECONDS,
      });
      // Do not assume service acknowledgements arrive at any particular rate.
      const remaining = PULSE_SECONDS * 1000 - (performance.now() - started);
      if (remaining > 0 && this._hold === hold) {
        await new Promise((resolve) => setTimeout(resolve, remaining));
      }
    } catch {
      if (this._hold === hold) this._endHold("Movement failed. Check Vector immediately.");
    } finally {
      this._pulsePending = false;
      this._kick();
    }
  }

  _endHold(message = "Released. Check Vector is stopped.", requestStop = true) {
    const hold = this._hold;
    if (!hold) return;
    // Invalidate before releasing capture; lostpointercapture can fire during release.
    this._hold = null;
    this._placeKnob(0, 0);
    if (hold.pointerId !== undefined && hold.control.hasPointerCapture(hold.pointerId)) {
      try {
        hold.control.releasePointerCapture(hold.pointerId);
      } catch {
        // Stop even if the pointer disappeared before its capture was released.
      }
    }
    this._status.textContent = message;
    if (requestStop) this._requestStop(hold.deviceId, hold.hass);
  }

  async _requestStop(deviceId, hass, explicit = false) {
    if (!deviceId || this._stops.has(deviceId)) return;
    this._stops.add(deviceId);
    try {
      await hass.callService("vector", "stop_all_motors", { device_id: deviceId });
      if (explicit && !this._hold) this._status.textContent = "Stop acknowledged. Check Vector is stopped.";
    } catch {
      if (this._hold?.deviceId === deviceId) this._endHold("Stop not confirmed. Check Vector immediately.", false);
      this._status.textContent = "Stop not confirmed. Check Vector immediately.";
    } finally {
      this._stops.delete(deviceId);
      this._kick();
    }
  }
}

if (!customElements.get("vector-control-card")) {
  customElements.define("vector-control-card", VectorControlCard);
}
