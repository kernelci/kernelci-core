#!/bin/bash

set -e

BUILD_DEPS="\
    bison \
    ca-certificates \
    cmake \
    curl \
    flex \
    g++ \
    gcc \
    libc6-dev \
    libmnl-dev \
    libpcap-dev \
    libssl-dev \
    make \
    xz-utils \
"

RUNTIME_DEPS="\
    ebtables \
    libmnl0 \
    libpcap0.8t64 \
    ndisc6 \
    traceroute \
"

IPTABLES_VERSION=1.8.13
IPTABLES_SHA256=1afcd33da9e8f913ace6a2126788162e207e26f5d5e29c6573c0e581ffc58b99

PACKETDRILL_COMMIT=15ab46aedd01a5e664ec5cfb2b1888328cdd3901
PACKETDRILL_SHA256=40b61edd03eb79b5a6e7482e202bfe79387c7661b757f9c7b0418657f2090b3d

MTOOLS_VERSION=3.2
MTOOLS_SHA256=855bfed83318bad88fa1c0e25c52c808fa20dae25b9ae0f80bfd67f5fd4fd627

LIBPSAMPLE_COMMIT=62bb27d9a49424e45191eee81df7ce0d8c74e774
LIBPSAMPLE_SHA256=e559c8934fb23713dacee04678a92794747c40352cf50b55c7daddc2de1acd85

fetch() {
    local url=$1 sha256=$2 dir=$3
    mkdir -p "${dir}"
    curl -fL -o "${dir}.tar" "${url}"
    echo "${sha256}  ${dir}.tar" | sha256sum -c -
    tar -xf "${dir}.tar" -C "${dir}" --strip-components=1
}

apt-get install --no-install-recommends -y ${BUILD_DEPS}
apt-get install --no-install-recommends -y ${RUNTIME_DEPS}

mkdir /usr/share/alsa
curl -L -o /tmp/alsa-ucm-conf.tar.gz https://github.com/alsa-project/alsa-ucm-conf/archive/refs/heads/master.tar.gz
tar xvzf /tmp/alsa-ucm-conf.tar.gz -C /usr/share/alsa --strip-components=1 --wildcards "*/ucm" "*/ucm2"

mkdir /opt/platform-test-parameters
curl -L -o /tmp/platform-test-parameters.tar.gz https://github.com/kernelci/platform-test-parameters/archive/refs/heads/main.tar.gz
tar xvzf /tmp/platform-test-parameters.tar.gz -C /opt/platform-test-parameters --strip-components=1 --wildcards "*/kselftest"

mkdir -p /tmp/tests

fetch "https://deb.debian.org/debian/pool/main/i/iptables/iptables_${IPTABLES_VERSION}.orig.tar.xz" \
    "${IPTABLES_SHA256}" /tmp/tests/iptables
gcc -O2 -o /usr/local/bin/nfbpf_compile /tmp/tests/iptables/utils/nfbpf_compile.c -lpcap

fetch "https://github.com/google/packetdrill/archive/${PACKETDRILL_COMMIT}.tar.gz" \
    "${PACKETDRILL_SHA256}" /tmp/tests/packetdrill
cd /tmp/tests/packetdrill/gtests/net/packetdrill
./configure
make -j"$(nproc)"
install -m 755 packetdrill /usr/local/bin/packetdrill

fetch "https://github.com/troglobit/mtools/archive/refs/tags/v${MTOOLS_VERSION}.tar.gz" \
    "${MTOOLS_SHA256}" /tmp/tests/mtools
make -C /tmp/tests/mtools -j"$(nproc)"
make -C /tmp/tests/mtools install

fetch "https://github.com/Mellanox/libpsample/archive/${LIBPSAMPLE_COMMIT}.tar.gz" \
    "${LIBPSAMPLE_SHA256}" /tmp/tests/libpsample
cd /tmp/tests/libpsample
cmake -DCMAKE_POLICY_VERSION_MINIMUM=3.5 -DCMAKE_INSTALL_PREFIX=/usr .
make -j"$(nproc)"
make install
ldconfig

update-alternatives --set traceroute6 /usr/bin/traceroute6.db
update-alternatives --set ebtables /usr/sbin/ebtables-legacy

mkdir -p /etc/systemd/network
cat > /etc/systemd/network/99-default.link <<'LINK'
[Match]
OriginalName=*

[Link]
NamePolicy=keep kernel database onboard slot path
AlternativeNamesPolicy=database onboard slot path mac
MACAddressPolicy=none
LINK

cd /tmp
rm -rf /tmp/tests

apt-get remove --purge -y ${BUILD_DEPS}
apt-get autoremove --purge -y
apt-get clean

apt-get install -y initramfs-tools

/usr/local/bin/nfbpf_compile RAW "udp" > /dev/null
traceroute6 -V 2>&1 | grep -q "Modern traceroute"
[ "$(readlink -f "$(command -v ebtables)")" = /usr/sbin/ebtables-legacy ]
for tool in /usr/local/bin/packetdrill /usr/local/sbin/msend /usr/local/sbin/mreceive /usr/bin/psample; do
    [ -x "${tool}" ]
    if ldd "${tool}" | grep -q "not found"; then
        exit 1
    fi
done
