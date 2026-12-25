# BloodDrop

Blood-powered local file sharing for Fedora. Send files to and receive files from LocalSend devices on the same network.

Blood validates and encodes discovery, file offers, and upload responses. The Fedora adapter uses GTK 4 for the desktop interface and Python's OpenSSL-backed TLS for transport.

## Build and run

Install Blood 0.0.22 and Clang 16 or newer, then install the Fedora desktop dependencies:

```sh
sudo dnf install gtk4 python3-gobject openssl
./build.sh
./run.sh
```

## Send and receive

Open LocalSend on your phone and connect both devices to the same network. Select the phone in BloodDrop, then choose files or drop them onto the send area. Accept the transfer on your phone. To send back, select BloodDrop's device name in LocalSend and accept on Fedora.

Received files go into the `BloodDrop` subfolder of your system Downloads directory. Files with the same name are kept separately. BloodDrop checks the receiver's advertised TLS fingerprint before sending and asks for approval for incoming transfers.

BloodDrop uses LocalSend's default UDP and TCP port 53317. Quit any other LocalSend client on Fedora while running BloodDrop. The local firewall must allow these ports from the trusted local network.

This version supports IPv4 multicast discovery, HTTPS, individual files and batches. PIN-protected receivers, folder trees and interrupted-transfer resumption are outside this release. Use a LocalSend receiver with encryption enabled.

## Checks

```sh
(cd core && blood check && blood lint && blood test)
./build.sh
python3 -m unittest discover -s tests
```

[LocalSend protocol](https://github.com/localsend/protocol) · [Blood](https://github.com/anomalyco/blood)
