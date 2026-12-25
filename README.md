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

Download the **RPM** or **AppImage** from the [latest GitHub release](https://github.com/akamusti/BloodDrop/releases/latest). Both packages target 64-bit Fedora.

### RPM

Install the downloaded RPM, then open **BloodDrop** from your application menu.

```sh
sudo dnf install ./blooddrop-*.x86_64.rpm
```

### AppImage

Mark the downloaded AppImage as executable in your file manager and open it. It uses Fedora's system Python, GTK 4, PyGObject, and OpenSSL. Install these only if they are missing:

```sh
sudo dnf install gtk4 python3-gobject openssl
```

If FUSE is unavailable, use `APPIMAGE_EXTRACT_AND_RUN=1 ./BloodDrop-0.1.0-x86_64.AppImage`.

## Send and receive

1. Connect Fedora and your phone to the same Wi-Fi, then open BloodDrop and LocalSend.
2. In **Send**, choose or drop files, select a nearby device, and start the transfer.
3. To send from your phone, select BloodDrop's device name in LocalSend and accept the incoming request on Fedora.

Use **Cancel** in the transfer bar to stop an outgoing transfer and keep BloodDrop open. Files already delivered stay on the receiving device.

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
| `packaging/` | RPM spec and desktop launchers |

Build from source with Blood 0.0.22, Clang 16 or later, and the Fedora runtime packages listed above.

```sh
./scripts/run
(cd core && blood check && blood lint && blood test)
./scripts/build
PYTHONPATH=src python3 -m unittest discover -s tests
```

To build the release packages, install `rpm-build`, `desktop-file-utils`, and `ImageMagick`, then supply the official x86_64 AppImage tool and runtime:

```sh
APPIMAGETOOL=/path/to/appimagetool APPIMAGE_RUNTIME=/path/to/runtime-x86_64 ./scripts/package
```

[LocalSend protocol](https://github.com/localsend/protocol) · [Blood language](https://github.com/anomalyco/blood)
