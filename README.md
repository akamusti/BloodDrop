<p align="center">
  <img src="src/blooddrop/assets/blooddrop.svg" width="56" alt="">
</p>

<h1 align="center">BloodDrop</h1>

<p align="center">Local file sharing for Fedora, powered by Blood.</p>

<p align="center">
  <a href="#install-on-fedora">Install</a> ·
  <a href="#send-and-receive">Send and receive</a> ·
  <a href="#development">Development</a>
</p>

<p align="center">
  <img src="docs/images/send.png" width="900" alt="BloodDrop on Fedora with two files selected and two nearby devices">
</p>

BloodDrop finds LocalSend devices on the same Wi-Fi and sends files directly over the local network. The desktop app shows nearby devices, incoming requests, and live transfer speed.

## Install on Fedora

Use Blood 0.0.22 and Clang 16 or later to build the protocol library. Install the desktop runtime dependencies, then build and launch:

```sh
sudo dnf install gtk4 python3-gobject openssl
./scripts/build
./scripts/run
```

## Send and receive

1. Connect Fedora and your phone to the same Wi-Fi, then open BloodDrop and LocalSend.
2. In **Send**, choose or drop files, select a nearby device, and start the transfer.
3. To send from your phone, select BloodDrop's device name in LocalSend and accept the incoming request on Fedora.

Received files go to the `BloodDrop` subfolder of your system Downloads directory. Files with the same name are saved separately.

BloodDrop uses IPv4 multicast and HTTPS on LocalSend's default UDP/TCP port 53317. If discovery fails, check that the port is available and allowed on your trusted local network. Large batches reuse the HTTPS connection when the receiver supports it. The client checks the advertised certificate fingerprint on each new connection.

The first release supports individual files and batches. PIN-protected receivers, folder trees, and interrupted-transfer resumption are outside this release. Use LocalSend with encryption enabled.

## Development

| Directory | Contents |
| --- | --- |
| `core/` | Blood codec and protocol validation |
| `src/blooddrop/` | GTK desktop UI, assets, and HTTPS adapter |
| `scripts/` | Build and launch commands |
| `tests/` | Integration tests for discovery and file transfers |

```sh
(cd core && blood check && blood lint && blood test)
./scripts/build
PYTHONPATH=src python3 -m unittest discover -s tests
```

[LocalSend protocol](https://github.com/localsend/protocol) · [Blood language](https://github.com/anomalyco/blood)
