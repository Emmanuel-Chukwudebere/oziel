# Oziel Remote — Android App (M3, Optional)

Optional native Android companion for **Oziel**, sharing the exact same encrypted relay protocol as `https://oziel.vercel.app`. Use this when you want:

- **Screen-off listening** via `OzielForegroundService`
- **Biometric unlock** (`BiometricPrompt`) backed by Android Keystore keys
- **Low-memory footprint** targeting `<120 MB` idle / `<160 MB` active PSS on 3 GB RAM devices (e.g. UMIDIGI A11, LineageOS 23.2 / Android 16)

## Wire Compatibility
- Relay: `wss://oziel-relay.oziel-relay.workers.dev/v1/ws/<host_id>?role=client`
- Binary frame tags:
  - `0x01`: Phone → Host PCM (`16 kHz`, mono, `int16`)
  - `0x02`: Host → Phone PCM (`24 kHz`, mono, `int16`)
  - `0x03`: Host → Phone screenshot bytes (`JPEG/PNG`)
- Control JSON: `hello`, `eyes.capture`, `stream.start`, `stream.stop`, `trash.undo`, `tool.abort`, `system.lock`, `session.list`, `session.start`, `session.input`, `session.yield`, `session.take_over`, `session.stop`, `approval.respond`.

## Build
Open `android/` in Android Studio (Ladybug+ / JDK 17+) and run `./gradlew assembleDebug`.
