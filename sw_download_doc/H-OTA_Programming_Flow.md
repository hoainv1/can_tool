# Automotive H-OTA ECU Programming Flow

## Overall Progress

```
████████████████████████░░░░░░░░░░░░ 68%
```

---

```text
┌──────────────────────────────────────────────┐
│         Extended Diagnostic Session          │
├──────────────────────────────────────────────┤
│            Global Message · 10 83            │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│               DTC Setting Off                │
├──────────────────────────────────────────────┤
│            Global Message · 85 82            │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│          Disable Fail Safe Reaction          │
├──────────────────────────────────────────────┤
│         Global Message · 31 81 FF 05         │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│         Disable Message Transmission         │
├──────────────────────────────────────────────┤
│          Global Message · 28 81 01           │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│                Preconditions                 │
├──────────────────────────────────────────────┤
│ A  Routine Control                           │
│    Check Prog Preconditions (31 01 FF 03)    │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│             Programming Session              │
├──────────────────────────────────────────────┤
│ B  Diagnostic Session Control                │
│    Programming Session (10 02)               │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│              ECU Identification              │
├──────────────────────────────────────────────┤
│ C  Read Data By Identifier                   │
│    Diagnostic Version/Variant (22 F1 00)     │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│               Security Access                │
├──────────────────────────────────────────────┤
│ D  Security Access                           │
│    Req Seed (27 05), Send Key (27 06)        │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│              Write Fingerprint               │
├──────────────────────────────────────────────┤
│ E  Write Data By Identifier                  │
│    Write Fingerprint (2E F1 5A)              │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│           Pre-Download Validation            │
├──────────────────────────────────────────────┤
│ F  Download Software Interlock (SWIL) 1      │
│    (Optional)                                │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│                 Erase Memory                 │
├──────────────────────────────────────────────┤
│ G  Routine Control                           │
│    Erase Routine (31 01 FF 00)               │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│               Request Download               │
├──────────────────────────────────────────────┤
│ I  Request Download (34)                     │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│                Transfer Data                 │
├──────────────────────────────────────────────┤
│ J  Transfer Data (36)                        │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│                Transfer Exit                 │
├──────────────────────────────────────────────┤
│ K  Transfer Exit (37)                        │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│              Verify Programming              │
├──────────────────────────────────────────────┤
│ L  Routine Control                           │
│    Check Routine (31 01 FF 01)               │
└──────────────────────────────────────────────┘
                       │
                       ▼

┌──────────────────────────────────────────────┐
│                  ECU Reset                   │
├──────────────────────────────────────────────┤
│ M  ECU Reset                                 │
│    Hard Reset (11 01)                        │
└──────────────────────────────────────────────┘
```

---

## Mapping to CS-11825 (Figures 3 and 4)

The diagram follows the sequences of CS-11825: the **Pre-Programming Sequence** (Figure 3, stages
P1-P4) and the **Major-Programming Sequence** (Figure 4, steps A-M). Step **H** of Figure 4
(Download Software Interlock 2, optional) is **not** part of this flow, because the FBL does not
use it. Request bytes are hex.

| # | Code | Stage (box)                  | CS-11825 service                                       | Request                            |
|---|------|------------------------------|--------------------------------------------------------|------------------------------------|
| 1 | P1   | Extended Diagnostic Session  | Diagnostic Session Control - Extended Diagnostic Session | `10 83` (global)                 |
| 2 | P2   | DTC Setting Off              | Control DTC Setting - DTC Setting Type = Off           | `85 82` (global)                   |
| 3 | P3   | Disable Fail Safe Reaction   | Routine Control - Disable Fail Safe Reaction           | `31 81 FF 05` (global)             |
| 4 | P4   | Disable Message Transmission | Communication Control - Disable Message Transmission   | `28 81 01` (global)                |
| 5 | A    | Preconditions                | Routine Control - Check Prog Preconditions             | `31 01 FF 03`                      |
| 6 | B    | Programming Session          | Diagnostic Session Control - Programming Session       | `10 02`                            |
| 7 | C    | ECU Identification           | Read Data By Identifier - Diagnostic Version/Variant   | `22 F1 00`                         |
| 8 | D    | Security Access              | Security Access - Req Seed, Send Key                   | `27 05`, `27 06 <key>`             |
| 9 | E    | Write Fingerprint            | Write Data By Identifier - Write Fingerprint           | `2E F1 5A <fingerprint>`           |
| 10 | F   | Pre-Download Validation      | Download Software Interlock (SWIL) 1 (optional)        | `34`, `36`.., `37`, `31 01 FF 01`  |
| 11 | G   | Erase Memory                 | Routine Control - Erase Routine                        | `31 01 FF 00`                      |
| 12 | I   | Request Download             | Request Download                                       | `34`                               |
| 13 | J   | Transfer Data                | Transfer Data                                          | `36` (repeated per block)          |
| 14 | K   | Transfer Exit                | Transfer Exit                                          | `37`                               |
| 15 | L   | Verify Programming           | Routine Control - Check Routine                        | `31 01 FF 01 00 04 <CRC32>`        |
| 16 | M   | ECU Reset                    | ECU Reset - Hard Reset                                 | `11 01`                            |

Notes:

- **P1-P4** are global messages (functional address `0x441`, suppress-positive-response bit set, so
  no ECU answers). CS-11825 4.1.1 requires them in exactly this order. They are only sent while the
  *Functional network messages* option is on; otherwise the four boxes are shown as *skipped*.
- **Stage F** is the optional Software Interlock (SWIL 1): the flash driver is sent to RAM with
  `34` / `36` / `37` and checked with `31 01 FF 01` before the erase. It is skipped when no flash
  driver is selected.
- **Loops in Figure 4:** `36` repeats until all data of a segment is sent (J), I-K repeat per memory
  segment, and E-L repeat per software block. This tool sends the flash driver in F and then the
  application once, as the recorded vFlash trace does, so the loops are unrolled.
- If anything fails or the user presses Stop after P1 has started, the network is restored with the
  Post-Programming Sequence (Figure 6: `10 83`, `28 80 01`, `31 82 FF 05`, `85 81`, `10 81`). On
  success the same restore runs at the end of **ECU Reset**.
- Implementation: `PRE_PROGRAMMING_SEQUENCE` and the `S_*` stage constants in
  `core/flash_engine.py`; the flow itself is `default_sequence()` in `core/sequence.py`.

---

## Saving and importing a sequence (for testing)

This flow is only the *default* sequence. On the Software Download page:

- **Save Current Sequence...** writes the flow shown, with the current options and timing, as JSON.
- **Import Sequence...** asks for a predefined JSON sequence and replaces the flow with it (stages, steps and the
  options stored in the file). A tester can reorder or skip stages, change request bytes, expect a negative
  response, add delays and so on. A file with mistakes is refused and every problem is listed.
- **Default** goes back to the flow above.

The file format, the step types and ready-to-copy examples are in [sequences/README.md](../sequences/README.md).
