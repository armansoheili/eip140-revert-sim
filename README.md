# eip140-revert-sim

A small, dependency-free Python simulator of **EIP-140**, the `REVERT`
opcode (0xfd) introduced in the Byzantium fork.

Before EIP-140, a contract that wanted to fail could only execute an
invalid opcode: every state change was rolled back, *all* remaining gas
was burned, and the caller learned nothing about why. `REVERT` kept the
rollback but fixed the rest:

- the remaining gas is **refunded** to the caller,
- a slice of memory is returned as **returndata**, so failures can carry
  a reason — usually an ABI-encoded `Error(string)` (selector
  `0x08c379a0`) or `Panic(uint256)` (selector `0x4e487b71`),
- the opcode itself costs **0 gas**; only memory expansion for the
  returned slice is charged, `C_mem(w) = 3*w + w² // 512` for `w`
  32-byte words.

## What's inside

`eip140.py` models:

- `revert_available(fork)` — REVERT exists from Byzantium onwards;
  before that, 0xfd is an invalid opcode.
- `memory_cost()` / `revert_gas()` — the expansion-only gas charge.
- `encode_error()` / `encode_panic()` / `decode_revert()` — building and
  reading revert payloads, including the Solidity panic-code table.
- `require(condition, message)` — Solidity-style guard raising `Revert`.
- `Frame` — a call frame over a scratch copy of storage with
  `write()`, `commit()` (RETURN path), `revert()` (rollback + refund)
  and `invalid()` (exceptional halt: rollback, no refund, no data).
- `gas_saved_vs_invalid()` and `bubble_up()` — why REVERT beats burning
  gas, and how callers re-revert with the inner call's reason.

## Run it

```bash
python3 eip140.py            # demo: a reverted withdrawal
python3 -m doctest eip140.py # 43 doctests
```
