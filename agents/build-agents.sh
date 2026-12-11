#!/bin/sh
set -eu
cd "$(dirname "$0")"
: "${CC:=riscv64-unknown-linux-gnu-gcc}"
: "${OBJCOPY:=riscv64-unknown-linux-gnu-objcopy}"
output=../build/agents
mkdir -p "$output"

build_nor_agent() {
    soc=$1 arch=$2 abi=$3 entry=$4 limit=$5 name=$6
    "$CC" -Os -Wall -Wextra -Werror -march="$arch" -mabi="$abi" -mcmodel=medany \
        -msmall-data-limit=0 -mno-relax -fno-pic -fno-builtin -fno-stack-protector \
        -nostdlib -Wl,--no-relax,--build-id=none "-DSOC_$soc" \
        "-Wl,--defsym,SERVICE_BASE=$entry,--defsym,SERVICE_LIMIT=$limit" \
        -Wl,-T,aicmaster_nor_agent.ld aicmaster_nor_agent.c -o "$output/$name.elf"
    "$OBJCOPY" -O binary "$output/$name.elf" "$output/$name.bin"
    sha256sum "$output/$name.bin"
}

build_nor_agent D125 rv32imac ilp32 0x30043100 0x30043d00 aicmaster_d125_nor
build_nor_agent D211 rv64imac lp64 0x112000 0x114000 aicmaster_d211_nor

"$CC" -Os -march=rv32imac -mabi=ilp32 -mcmodel=medany \
    -msmall-data-limit=0 -mno-relax -fno-pic -fno-builtin \
    -fno-stack-protector -nostdlib -Wl,--no-relax \
    -Wl,-T,aicmaster_d125_read_agent.ld aicmaster_d125_read_agent.c -o "$output/aicmaster_d125_read.elf"
"$OBJCOPY" -O binary "$output/aicmaster_d125_read.elf" "$output/aicmaster_d125_read.bin"
sha256sum "$output/aicmaster_d125_read.bin"
