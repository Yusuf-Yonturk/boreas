# boreas_smu

Single-purpose GPL-2.0-only x86_64 kernel module for the AMD Ryzen SMU MP1
temperature ceiling. Only explicitly supported AMD family/model pairs are
accepted. Every SMN access uses the kernel AMD API, node 0, under the BIOS
`\_SB.AM00` ACPI mutex and a local mutex. Without that ACPI mutex, loading fails,
except on Renoir/Lucienne/Cezanne, whose BIOS writes the mailbox without any
lock: there the module uses the local mutex only.
The local mutex is taken first and the ACPI mutex second, so the 500 ms ACPI
timeout counts only the time the BIOS holds it; the ready poll has a 200 ms
timeout and the reply poll 5 s. Commands are at least 50 ms apart: a caller
that comes sooner sleeps for the rest, before the ACPI mutex is taken.
Initialization logs the initial response and queries the SMU version. Unloading
only deregisters the device and does not change the ceiling, limits or offset.

## ABI version 2

`/dev/boreas-smu` has mode `0600`; every ioctl requires `CAP_SYS_ADMIN`.
The request is 32 bytes, with little-endian 32-bit fields on x86:

```c
#include <linux/types.h>
#include <sys/ioctl.h>

struct boreas_smu_req {
    __u32 abi;
    __u32 op;
    __u32 arg;
    __u32 status;
    __u32 result;
    __u32 reserved[3];
};
#define BOREAS_SMU_IOC _IOWR('B', 0x74, struct boreas_smu_req) /* 0xC0204274 */
```

Set `abi = 2` and all `reserved` fields to zero, except `reserved[0]` of
SET_LIMIT, which carries the limit kind. Input `status` and `result`
are ignored. The layout also supports 32-bit callers on an x86_64 kernel.

| op | arg | SMU command |
| --- | --- | --- |
| 1, GET_VERSION | 0 | `0x02`, argument0 = 1 |
| 2, SET_TCTL | 75 through 96 degrees C, inclusive | CPU group's tctl command, argument0 = arg |
| 3, GET_CAPS | 0, or 1 to run the read-only Curve Optimizer probe once | none; `result` = bits LIMITS 0x1, CO 0x2, CO_READ 0x4, PROBED 0x8 |
| 4, SET_LIMIT | value; `reserved[0]` = kind | MP1, the group's command for the kind |
| 5, SET_CO_ALL | signed offset -30 through 0 | PSMU `0x07`, argument0 = offset as 16-bit two's complement |
| 6, GET_CO | `(ccd << 28) \| (core << 20)`, ccd 0..1, core slot 0..7 | PSMU `0xD5`; `result` sign-extended from 16 bits |

Ops 3 to 6 (CPU tuning) exist only on CPUs marked `tuning` in the module's
table (Dragon Range / Raphael, family 0x19 model 0x61); elsewhere ops 4 to 6
return `EOPNOTSUPP` and GET_CAPS answers 0. A module older than these ops
returns `EINVAL`. SET_LIMIT kinds and the module's accepted ranges (out of
range is `ERANGE`): 1 STAPM mW 5000..200000 (`0x4f`), 2 fast PPT mW
5000..200000 (`0x3e`), 3 slow PPT mW 5000..200000 (`0x5f`), 4 STAPM time s
1..3600 (`0x4e`), 5 slow PPT time s 1..3600 (`0x60`), 6 TDC mA 20000..250000
(`0x3c`); command ids from RyzenAdj `lib/api.c`. SET_CO_ALL and GET_CO need
the CO bit, which only a successful probe sets: the probe is never run at load.
The PSMU mailbox (`0x03B10524` / `0x03B10570` / `0x03B10A40`) has its own
"no reply" flag, so a silent PSMU never stops the MP1 ceiling: once it stopped
answering, GET_CAPS no longer reports the CO bits (SET_CO_ALL and GET_CO answer
`EOPNOTSUPP`), while the limits and the ceiling keep working. A probe that met
`EBUSY` or a mailbox not ready yet sets no PROBED bit and runs again on the
next GET_CAPS with arg 1.

An ioctl returning 0 fills `status` and `result` (SMU argument0). Check `status`:
`0x01` OK, `0xFF` failed, `0xFE` unknown command, `0xFD` rejected (prerequisite),
`0xFC` busy. A non-OK SMU reply is still returned as data, not errno.
Version decoding: `major = (result >> 16) & 0xff`,
`minor = (result >> 8) & 0xff`, `patch = result & 0xff`.

Transport errors are `EBUSY` (the BIOS held the ACPI lock for 500 ms; the
mailbox was not touched and the call can be repeated), `ETIMEDOUT` (mailbox poll), and `EIO`
(SMN access). Validation/access errors are `EINVAL`, `EPERM`, `ENOTTY` (unknown
ioctl), `EOPNOTSUPP` (tuning op not offered on this CPU), `ERANGE` (tuning value
out of range) and `EFAULT` (user copy). An errno after command submission does not
prove that the SMU left the ceiling unchanged.

## Build

From the repository root, with matching kernel headers and compiler installed:

```sh
make -C smu
make -C smu clean
make -C smu KDIR=/usr/lib/modules/6.18.60-2-cachyos-lts/build
make -C smu clean
make -C smu KDIR=/usr/lib/modules/7.3.4-1-cachyos/build LLVM=1
modinfo smu/boreas_smu.ko | grep -E '^(license|description)'
make -C smu clean
```

For a different installed kernel, set `KDIR=/lib/modules/<release>/build`;
use `LLVM=1` for a Clang kernel. `dkms.conf` describes package `boreas-smu`,
version `1`, restricted to x86_64 kernels with `CONFIG_ACPI`.
