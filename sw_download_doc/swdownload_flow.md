# Software Download Flow (UDS over CAN ISO-TP)

Goal: flash `DCSD_Appl.hex` into the ECU from a tester (PC + CAN interface).
Every byte value below was decoded from the recorded vFlash trace `tools/vflash/trace/NetworkTrace_FBL.blf`
(a successful download), so it is known-good.

## 1. Who does what

| Actor | Role |
|-------|------|
| Tester (you / the AI agent's script) | Sends every request, parses hex, chunks data, calculates CRC, answers seed with key |
| Application (this repo) | Only handles **session switch** `$10 02`: sets reprogram flag `0xB5` in NvM, resets. Services `$34/$36/$37` in `appl/Diag/Diag_Swdl.c` are NRC stubs |
| FBL (bootloader, 0x10008000) | Does the actual download: `$27 05/06`, `$2E`, `$34`, `$36`, `$37`, `$31 FF00/FF01`, `$11` |

Source pointers: `appl/Diag/Diag_Session.c` (enter FBL), `appl/Diag/Diag_Routine.c` (FF03/FF05 in app),
`tools/vflash/DCSD.vflash` (reference tester config), `README.md` section 3.

## 2. Bus parameters

| Item | Value |
|------|-------|
| CAN | Classic CAN 11-bit, **125 kbit/s**, 8-byte frames |
| Tester -> ECU (physical) | `0x7AC` |
| ECU -> Tester | `0x52C` |
| Functional (broadcast) | `0x441` |
| Timing | P2 = 45 ms, P2* = 12005 ms (use 12 s) after NRC `0x78` |
| Flow control sent by ECU | `30 20 00` = ContinueToSend, **BlockSize 32**, STmin 0 |

NRC `7F <sid> 78` (response pending) appears before many positive responses (`$10 02`, `$27 06`, `$34`,
`$36` every block, `$37`, `$31`, `$11`). Keep waiting up to P2* for the real response. It is not an error.

## 3. UDS services used

| SID | Name | Use |
|-----|------|-----|
| `$10` | DiagnosticSessionControl | `83` extended (functional), `02` programming, `81` default at the end |
| `$85` | ControlDTCSetting | `82` off before, `81` on after |
| `$28` | CommunicationControl | `81 01` disable normal-msg Tx before, `80 01` re-enable after |
| `$3E` | TesterPresent | `3E 80` functional, every ~4 s during download |
| `$31` | RoutineControl | `FF05` fail-safe off/on, `FF03` preconditions, `FF00` erase, `FF01` CRC check |
| `$22` | ReadDataByIdentifier | `F100` (read once, answer `01 00 00 02`, informative only) |
| `$27` | SecurityAccess | level `05` seed / `06` key (programming level) |
| `$2E` | WriteDataByIdentifier | `F15A` fingerprint |
| `$34` | RequestDownload | announce one memory segment (address + size) |
| `$36` | TransferData | the data chunks |
| `$37` | RequestTransferExit | close the segment |
| `$11` | ECUReset | `01` hard reset to start the new app |

## 3a. Mandatory order (spec Figure 4 "Major-Programming Sequence")

```
A  31 01 FF 03   check programming preconditions
B  10 02         programming session
C  22 F1 00      read diagnostic version/variant
D  27 05 / 27 06 security access (seed, key)
 ┌─ per software block (flash driver, then application) ──────────────────────────┐
 │ E  2E F1 5A    write fingerprint                                               │
 │ F  SWIL 1      optional, not used in the trace                                 │
 │ G  31 01 FF 00 erase (trace: only for the application block, not the driver)   │
 │ H  SWIL 2      optional, not used in the trace                                 │
 │   ┌─ per memory segment ──────────────────┐                                    │
 │   │ I  34   request download              │                                    │
 │   │ J  36   transfer data (repeat/chunk)  │                                    │
 │   │ K  37   transfer exit                 │                                    │
 │   └───────────────────────────────────────┘                                    │
 │ L  31 01 FF 01 check routine (CRC)                                             │
 └────────────────────────────────────────────────────────────────────────────────┘
M  11 01         hard reset (after the last block)
```
Loops: J repeats until all data is sent; I-J-K repeats for each segment; E..L repeats for each block.
In section 4 the trace sends E once (before the driver), so E may not be repeated for the application
block; if the FBL rejects it, send E again before G.

## 4. Sequence (copy exactly; `->` tester request, `<-` ECU response)

### 4.1 Preparation
The first four lines are the CS-11825 Figure 3 Pre-Programming Sequence (global messages, order is mandatory).
```
-> 0x441  10 83                 extended session, no response (suppress bit)
-> 0x441  85 82                 DTC setting off, no response
-> 0x441  31 81 FF 05           fail-safe reactions off, no response
-> 0x441  28 81 01              disable Tx of normal messages, no response
-> 0x7AC  31 01 FF 03           check programming preconditions
<- 0x52C  71 01 FF 03 00        00 = no failed condition (low/high battery otherwise)
-> 0x7AC  10 02                 programming session
<- 0x52C  7F 10 78              (app is saving NvM then resetting into the FBL)
<- 0x52C  50 02 00 14 00 C8     FBL is now running
-> 0x7AC  22 F1 00              (optional) <- 62 F1 00 01 00 00 02
-> 0x7AC  27 05                 request seed
<- 0x52C  67 05 <seed 4B>       observed seed 00 01 00 00
-> 0x7AC  27 06 <key 4B>       observed key  00 00 00 04   (computed by SeedKey_Chrysler_SLP1.dll, see 7)
<- 0x52C  67 06                 (may be preceded by 7F 27 78)
-> 0x7AC  2E F1 5A <10 bytes>  fingerprint, trace used 00 00 8B 1A 06 03 FF FF FF FF
<- 0x52C  6E F1 5A
```
Send `3E 80` on `0x441` every ~4 s from here until the end.

### 4.2 Step A: flash driver (goes to RAM, runs inside the FBL)
Source: `tools/vflash/firmware/DCSD_flashdrv_*.hex`, one segment.
The address and size below are those of the driver in the recorded trace, **not constants**: the tester reads
them (and the CRC) from the selected HEX. `DCSD_flashdrv_v2.6.hex` is linked for 0x08010200
and is 0x290 B, so it sends `34 00 44 08 01 02 00 00 00 02 90`, one `$36` block (656 B) and CRC `AC B2 04 79`.
```
-> 34 00 44 <addr 4B> <size 4B>      trace: 34 00 44 08 01 0A 00 00 00 0E 00  (addr 0x08010A00, size 0xE00)
<- 74 40 00 00 03 FA                   max block length = 0x3FA = 1018
-> 36 01 <1016 B> ... 36 04 <rest>     chunk, see section 5 (4 blocks here)
-> 37                                  <- 77
-> 31 01 FF 01 00 04 <CRC32 4B>        CRC of the whole segment (trace: 4A E8 85 10)
<- 71 01 FF 01 00                      00 = check passed
```

### 4.3 Step B: erase application
```
-> 31 01 FF 00                         no parameters, FBL knows the app region, takes ~0.25 s
<- 71 01 FF 00 00                      (preceded by 7F 31 78)
```

### 4.4 Step C: application image
Source: `build/output/tviibe1m-gcc/<Config>/DCSD_Appl.hex`, segment starts at 0x10020000 (APPL region).
```
-> 34 00 44 10 02 00 00 00 01 FF F0    addr 0x10020000, size 0x0001FFF0 (131056 B in the trace)
<- 74 40 00 00 03 FA
-> 36 01 <1016 B> ... 36 81 <1008 B>   129 blocks (see section 5)
-> 37                                  <- 77
-> 31 01 FF 01 00 04 <CRC32 4B>        trace: EA AC E6 E9
<- 71 01 FF 01 00
```

### 4.5 Finish
```
-> 7AC  11 01                          <- 7F 11 78, then 51 01 (ECU resets into the new app)
-> 0x441  10 83     (wait for app to boot, ~100 ms steps)
-> 0x441  28 80 01  enable Tx again
-> 0x441  31 82 FF 05   stop fail-safe-off routine
-> 0x441  85 81     DTC setting on
-> 0x441  10 81     default session
```

## 5. How the hex file is split into chunks

```
 hex file ──parse──> address->byte map ──build segment──> 1 byte array ──split──> $36 blocks ──ISO-TP──> CAN frames
```

1. **Parse Intel HEX**: record `00` = data, `04` = extended linear address (upper 16 bits), `01` = EOF.
   Ignore `05`. Absolute address = (ext_addr << 16) + record_offset.
2. **Build segment**: segment start = lowest address, `size` = highest address + 1 - start.
   Gaps are filled with `0xFF`. This is the `address` / `size` sent in `$34`.
   (Trace: app size `0x1FFF0` is 16-byte aligned. If a hex has big gaps you may split into several segments,
   each with its own `$34 ... $37`, but this project's hex is one segment.)
3. **Chunk size**: from the `$34` response `74 40 <maxBlockLen 4B>`:
   `data_per_block = maxBlockLen - 2` (minus SID and block counter) = `0x3FA - 2` = **1016 bytes**.
   Last block carries the remainder (app: 1008 B, driver: 536 B).
4. **Each `$36` message** = `36 <blockCounter> <data>`. Counter starts at `0x01`, +1 per block, wraps `FF -> 00`.
   Next `$36` only after the ECU's `76 <same counter>` arrives (after any `7F 36 78`).
5. **ISO-TP segmentation** of one `$36` message (1018 B, too long for a single frame):

| Frame | Bytes (8 total) |
|-------|-----------------|
| First Frame | `1x xx` (`0x13 0xFA` = length 1018) + first 6 message bytes |
| ECU Flow Control | `30 20 00` |
| Consecutive Frame | `2N` (N = 1..F, then 0, 1, ...) + next 7 message bytes. 145 CFs per block |
| ECU Flow Control | after every 32 CFs, wait for another `30 20 00`, then continue |

   Pad unused bytes of the last frame (`0xFF` is fine).
   Honour STmin and BlockSize from the FC frame instead of hard-coding them.
6. **CRC** for `FF01`: CRC-32 (poly 0x04C11DB7, reflected, init/xorout 0xFFFFFFFF, i.e. Python `zlib.crc32`)
   over the whole segment byte array (including the 0xFF fill). Send big-endian after `00 04`.
   Verified against the trace: driver 3584 B -> `4AE88510`, app 131056 B -> `EAACE6E9`.

Reference chunk loop:
```python
data_per_block = max_block_len - 2                 # 1016
for i in range(0, len(seg), data_per_block):
    cnt = (i // data_per_block + 1) & 0xFF
    msg = bytes([0x36, cnt]) + seg[i:i + data_per_block]
    isotp_send(0x7AC, msg)                         # FF + CFs, obey ECU FC
    wait_positive(0x52C, bytes([0x76, cnt]))       # skip 7F 36 78
```

## 6. Failure handling (keep simple)

- Any final negative response (not `0x78`) -> stop, send `11 01` or power-cycle, report NRC.
- No response within P2* -> abort.
- `31 01 FF 01` status byte != `00` -> CRC/signature check failed, do not reset into the app.
- `$10 02` returns NRC `0x22` if battery voltage is outside 9.0 V to 16.5 V (app limits 90..165 in 0.1 V).