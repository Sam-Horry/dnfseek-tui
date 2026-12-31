# Build dnfseek from source into a self-contained PyInstaller executable.
#
# The Copr build runs in a clean chroot: uv (packaged in Fedora) creates the
# project's locked environment from uv.lock and PyInstaller (fetched from
# PyPI) freezes main.py together with CPython, textual and rapidfuzz. The
# resulting RPM therefore has no Python runtime dependencies. PyInstaller is
# not packaged in Fedora, so the Copr project must have internet access
# enabled for builds.
#
# Local test build (mirrors the Copr build):
#   ./packaging/build-rpm.sh
#
# Automation: .github/workflows/copr.yml builds the SRPM on a version tag and
# submits it to Copr. See packaging/README.md for the one-time setup.

Name:           dnfseek
Version:        0.2.1
Release:        1%{?dist}
Summary:        A TUI package browser for Fedora, built with Textual

License:        MIT
URL:            https://github.com/Sam-Horry/dnfseek-tui

# The bundle contains an x86-64 CPython interpreter.
BuildArch:      x86_64

# The payload is a prebuilt, already-stripped bundle: there is no useful
# debuginfo to extract.
%global debug_package %{nil}

# Pinned PyInstaller (fetched from PyPI; Fedora does not package it).
%global pyinstaller_version 6.22.3

# Tag archive of this repository. The extra path component makes GitHub serve
# the download under a filename matching the entry's basename.
Source0:        %{url}/archive/v%{version}/%{name}-tui-%{version}.tar.gz

# uv builds the locked environment and runs PyInstaller.
BuildRequires:  uv
BuildRequires:  ca-certificates

%description
dnfseek is a Textual terminal UI for browsing Fedora packages: search all,
installed or upgradable packages with fuzzy client-side filtering, preview
`dnf info` and dependencies, and run install/remove/reinstall/update actions
through sudo. CPython, Textual and rapidfuzz are bundled inside the
executable, so no system Python packages are required.

%prep
%autosetup -n %{name}-tui-%{version}

%build
# Freeze the app exactly like packaging/build-rpm.sh does locally. Fedora's uv
# ships /etc/uv/uv.toml with python-downloads = "manual", so the managed
# interpreter is installed explicitly (and UV_PYTHON_PREFERENCE=only-managed
# keeps the bundle independent of the chroot's system Python).
export UV_PYTHON_PREFERENCE=only-managed
uv python install "3.14"
uv run --frozen --python "3.14" \
    --with pyinstaller==%{pyinstaller_version} -- \
    pyinstaller --onefile --noconfirm --name dnfseek \
    --add-data "main.tcss:." main.py

%install
install -Dpm 0755 dist/dnfseek %{buildroot}%{_bindir}/%{name}

%files
%license LICENSE
%{_bindir}/%{name}

%changelog
* Thu Dec 31 2026 Samuel Horry <211251918+Sam-Horry@users.noreply.github.com> - 0.2.1-1
- fixed dependency issues

* Mon Dec 28 2026 Samuel Horry <211251918+Sam-Horry@users.noreply.github.com> - 0.2.0-1
- Added transaction previews and reverse-dependency warnings before package actions
- Added tabbed package details, background caching, history/undo, repository management and provider lookup
- Added description search and vim-style navigation throughout the UI
- Installed package details now use the local rpm database for speed
- Reordered command palette entries and removed tab switch animation

* Mon Dec 28 2026 Samuel Horry <211251918+Sam-Horry@users.noreply.github.com> - 0.1.14-1
- Changed default command palette style to be more central

* Mon Dec 21 2026 Samuel Horry <211251918+Sam-Horry@users.noreply.github.com> - 0.1.13-1
- Improved app performance, including cleaner startup and shutdown, fixes package list on startup and more.

* Sun Nov 29 2026 Samuel Horry <211251918+Sam-Horry@users.noreply.github.com> - 0.1.12-1
- Rebuild for Fedora 45

* Sun Oct 11 2026 Samuel Horry <211251918+Sam-Horry@users.noreply.github.com> - 0.1.11-1
- Updated to use sudo keepalive so that the app stays open for 30 minutes instead of 5

* Sun Sep 27 2026 Samuel Horry <211251918+Sam-Horry@users.noreply.github.com> - 0.1.9-1
- Initial RPM: PyInstaller-bundled dnfseek with no Python runtime deps
