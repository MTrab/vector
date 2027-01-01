# Optional Vector control card

The card is a manual dashboard resource for the expert motor-control services. It
is not installed into your dashboards automatically and does not create any
entities. Enable expert motor control for the intended robot in the integration's
options before using it.

**Use only under direct supervision on a clear floor.** Keep Vector away from
stairs, ledges, people, pets and obstacles. Do not use the card on a table or
leave it running unattended. An interrupted network connection can prevent a
stop command from reaching the robot; neither this card nor the expert services
are a substitute for being able to stop it physically.

## Installation

1. Copy `custom_components/vector/www/vector-control-card.js` from the installed
   integration to `/config/www/vector-control-card.js` (create the `www` directory
   if necessary).
2. In Home Assistant, enable Advanced Mode in your profile if needed. Open the
   dashboard resources settings, add `/local/vector-control-card.js` as a
   **JavaScript module** resource, and reload the dashboard. For a YAML-mode
   dashboard, define the resource in your normal Lovelace resource configuration.
3. Add a manual card and set its `device_id` to the Home Assistant device registry
   ID for the Vector you want to control. Use the same ID as the Vector expert
   actions in Developer Tools; it is not an entity ID or the robot's serial number.

```yaml
type: custom:vector-control-card
device_id: YOUR_VECTOR_DEVICE_ID
```

Press and hold a point on the joystick to drive; moving the pointer changes the
next wheel command. The head and lift controls also require a hold. Keyboard
users can focus the joystick and hold an arrow key, or hold Space/Enter on a head
or lift control. Release, move the joystick to the center, or use **Stop all
motors** to request a stop.

While held, the card sends individual 0.2-second movement requests, waiting for
the previous service call to finish before sending another. Movement can be
intermittent depending on Home Assistant and the robot's response time. Mouse or
touch release, pointer cancellation, lost pointer capture, focus loss, a hidden
page, or card removal ends the hold and requests a stop. A delayed or failed
request does not trigger a retry after the hold ends. Backend timeouts and motor
stop/release handling provide the separate safety boundary; the browser is not a
reliable real-time controller.

## Testing

The frontend tests use an isolated Chromium page with a simulated Home Assistant
`callService` implementation. They do not connect to a real robot. In a separate
Node.js development environment that has Playwright and its Chromium browser
installed, run from the repository root:

```sh
node --test tests/frontend/test-vector-control-card.cjs
```

For supervised physical validation, first enable the integration's expert
mode, put Vector on a clear floor, then test a short press and release of each
control at a time. Verify it stops on release, when the browser loses focus, and
when the explicit stop command is used. Do not intentionally disconnect a
moving robot. If a movement or stop request fails, verify the robot has stopped
before trying again.
