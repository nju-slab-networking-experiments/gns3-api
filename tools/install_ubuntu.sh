#!/bin/bash
# Standalone Ubuntu installer. Check only unless --install was requested.
set -eu
mode=check
backend=local
for arg in "$@"; do
    case "$arg" in
        --install) mode=install ;;
        --virtualbox) backend=virtualbox ;;
        --help) echo "Usage: bash tools/install_ubuntu.sh [--install] [--virtualbox]"; exit 0 ;;
        *) echo "Unknown option: $arg" >&2; exit 1 ;;
    esac
done
. /etc/os-release
[[ $ID == ubuntu ]] || { echo "Ubuntu required" >&2; exit 1; }
declare -a missing=()
need() {
    if ! command -v "$1" >/dev/null; then
        echo "Missing: $1 ($2)"
        missing+=("$2")
    fi
}
need gns3 gns3-gui
need gns3server gns3-server
need dynamips dynamips
need ubridge ubridge
need wireshark wireshark
need ssh openssh-client
if [[ $backend == local ]]; then
    need docker docker.io
    need virsh libvirt-clients
    [[ -x /usr/sbin/libvirtd ]] || need libvirtd libvirt-daemon-system
else
    need VBoxManage virtualbox
fi
if (("${#missing[@]}")); then
    [[ $mode == install ]] || exit 2
    sudo apt-get update
    for pkg in "${missing[@]}"; do
        candidate=$(LC_ALL=C apt-cache policy "$pkg" | awk '/Candidate:/ {print $2}')
        if [[ -z $candidate || $candidate == '(none)' ]]; then
            echo "No APT candidate for $pkg. Configure a compatible Ubuntu/GNS3 repository first." >&2
            exit 1
        fi
        if [[ $pkg == gns3-* && ! $candidate =~ ^([0-9]+:)?2\.2\. ]]; then
            echo "$pkg $candidate does not match GNS3 2.2" >&2
            exit 1
        fi
    done
    sudo apt-get install "${missing[@]}"
    args=()
    if [[ $backend == virtualbox ]]; then args+=(--virtualbox); fi
    exec bash "$0" "${args[@]}"
fi
gns3server --version | grep -E '2\.2\.' || { echo 'GNS3 Server 2.2 required'; exit 2; }
if [[ $backend == local ]]; then
    docker --host unix:///var/run/docker.sock info >/dev/null || { echo 'Check Docker service and user permissions'; exit 2; }
    LC_ALL=C virsh -c qemu:///system net-list | grep -w default >/dev/null || { echo 'Check libvirt default network for NAT'; exit 2; }
fi
echo "Prerequisites detected. Run start.sh as your regular desktop user."
