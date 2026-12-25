Name:           blooddrop
Version:        0.1.1
Release:        1%{?dist}
Summary:        Local file sharing for Fedora
License:        LicenseRef-BloodDrop AND MIT
URL:            https://github.com/akamusti/BloodDrop
Source0:        %{name}-%{version}.tar.gz
Source1:        libblooddrop.so

ExclusiveArch:  x86_64
Requires:       gtk4
Requires:       python3
Requires:       python3-gobject
Requires:       /usr/bin/openssl

%global debug_package %{nil}

%description
Share files with nearby devices on the local network. BloodDrop is a GTK
desktop application with a protocol core written in Blood and support for
sending to and receiving from LocalSend devices.

%prep
%autosetup

%install
bash packaging/install-tree "%{buildroot}" "%{SOURCE1}"

%files
%license %{_licensedir}/%{name}/Blood-LICENSE.txt
%{_bindir}/blooddrop
%{_libdir}/blooddrop/
%{_datadir}/applications/io.github.akamusti.BloodDrop.desktop
%{_datadir}/icons/hicolor/scalable/apps/io.github.akamusti.BloodDrop.svg

%changelog
* Fri Dec 25 2026 BloodDrop contributors - 0.1.1-1
- Overlap uploads in small-file batches.

* Fri Dec 25 2026 BloodDrop contributors - 0.1.0-1
- Package BloodDrop for Fedora and add outgoing transfer cancellation.
