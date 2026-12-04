#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")/.."
mkdir -p .tools/bin
cd .tools
asset=linux_czkawka_cli_x86_64
package=libimage-exiftool-perl_13.25+dfsg-1_all.deb
[ -f "$asset" ] || gh release download --repo qarmin/czkawka 12.0.2 --pattern "$asset"
[ -f "$package" ] || apt download libimage-exiftool-perl=13.25+dfsg-1
printf '%s\n' \
    "61e7e8ac3f42338957ddc0739df653b9df6ff2958cab3b4cce14663b39c40843  $asset" \
    "324fb82576c7f40b00bd007d008468efebb949eb7c746020be2d64b197060428  $package" | sha256sum -c -
chmod 700 "$asset"
dpkg-deb -x "$package" exiftool
ln -sfn "../$asset" bin/czkawka_cli
printf '%s\n' '#!/bin/sh' 'root=$(CDPATH= cd -- "$(dirname -- "$0")/../exiftool" && pwd) || exit 1' 'PERL5LIB="$root/usr/share/perl5${PERL5LIB:+:$PERL5LIB}" exec perl "$root/usr/bin/exiftool" "$@"' > bin/exiftool
chmod 700 bin/exiftool
bin/czkawka_cli --version
bin/exiftool -ver
