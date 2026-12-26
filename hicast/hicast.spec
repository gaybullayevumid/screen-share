Name:           hicast
Version:        0.7.3
Release:        1%{?dist}
Summary:        Screen mirroring to Hisense / EShare receivers

License:        LicenseRef-Proprietary
URL:            https://github.com/gaybullayevumid/screen-share
Source0:        https://github.com/gaybullayevumid/screen-share/archive/refs/tags/v%{version}.tar.gz

BuildArch:      noarch

Requires:       python3 >= 3.10
Requires:       python3-gobject
Requires:       gtk4
Requires:       gstreamer1
Requires:       gstreamer1-plugins-base
Requires:       gstreamer1-plugins-good
Requires:       gstreamer1-plugins-bad-free
Requires:       gstreamer1-plugins-ugly-free
Requires:       xdg-desktop-portal

Recommends:     xdg-desktop-portal-gtk
Recommends:     pulseaudio-utils

%description
hicast mirrors a Linux desktop, including video and system audio, to Hisense
smart boards and TVs running the Hi投屏 / EShare receiver. It provides a
GTK4 interface and command-line operation.

%prep
%autosetup -n screen-share-%{version}

%build
# Pure Python application; no compilation step is required.

%install
install -d %{buildroot}%{_bindir}
install -d %{buildroot}%{_datadir}/hicast
install -d %{buildroot}%{_datadir}/applications
install -d %{buildroot}%{_datadir}/icons/hicolor/scalable/apps

# Python application package
cp -a hicast/hicast %{buildroot}%{_datadir}/hicast/
find %{buildroot}%{_datadir}/hicast -type d -name __pycache__ -prune -exec rm -rf {} +

# Optional local test receiver
if [ -f hicast/tools/fake_receiver.py ]; then
    install -pm 0644 hicast/tools/fake_receiver.py \
        %{buildroot}%{_datadir}/hicast/fake_receiver.py
fi

# Command-line launcher
cat > %{buildroot}%{_bindir}/hicast <<'EOF'
#!/bin/sh
exec env PYTHONPATH="%{_datadir}/hicast${PYTHONPATH:+:$PYTHONPATH}" \
    python3 -m hicast "$@"
EOF
chmod 0755 %{buildroot}%{_bindir}/hicast

# Desktop launcher and icon
sed 's|^Exec=hicast|Exec=%{_bindir}/hicast|' \
    hicast/data/hicast.desktop \
    > %{buildroot}%{_datadir}/applications/hicast.desktop

install -pm 0644 hicast/hicast/icons/hicast.svg \
    %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/hicast.svg

%files
%{_bindir}/hicast
%{_datadir}/hicast/
%{_datadir}/applications/hicast.desktop
%{_datadir}/icons/hicolor/scalable/apps/hicast.svg
%doc hicast/README.md

%changelog
* Wed Dec 23 2026 Package Builder <noreply@example.invalid> - 0.7.3-1
- Initial RPM packaging
