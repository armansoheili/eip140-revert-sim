"""EIP-140 REVERT opcode simulator (pure Python, no dependencies).

EIP-140 shipped in Byzantium. Before it, a contract that wanted to fail
could only burn all of its gas with an invalid opcode (0xfe) and could
not hand any explanation back to its caller. REVERT (opcode 0xfd) fixed
both halves of that:

* the call frame's state changes are rolled back, exactly as with an
  exceptional halt, but
* the *remaining* gas is refunded to the caller instead of being burned,
  and
* a slice of memory is returned as returndata, so the caller (and the
  user) can see *why* it failed -- usually an ABI-encoded
  ``Error(string)`` or ``Panic(uint256)`` payload.

REVERT itself costs 0 gas; the only charge is memory expansion for the
returned slice, ``C_mem(w) = 3*w + w**2 // 512`` for ``w`` 32-byte words.

Run the doctests with::

    python3 -m doctest eip140.py -v
"""

REVERT_OPCODE = 0xFD
RETURN_OPCODE = 0xF3
STOP_OPCODE = 0x00
INVALID_OPCODE = 0xFE

#: Forks in order; REVERT exists from Byzantium onwards.
FORKS = ["frontier", "homestead", "tangerine", "spurious", "byzantium",
         "constantinople", "istanbul", "berlin", "london", "shanghai",
         "cancun"]

ERROR_SELECTOR = bytes.fromhex("08c379a0")   # Error(string)
PANIC_SELECTOR = bytes.fromhex("4e487b71")   # Panic(uint256)

PANIC_REASONS = {
    0x00: "generic compiler panic",
    0x01: "assert(false)",
    0x11: "arithmetic overflow/underflow",
    0x12: "division or modulo by zero",
    0x21: "enum conversion out of range",
    0x22: "corrupted storage byte array",
    0x31: "pop() on an empty array",
    0x32: "array index out of bounds",
    0x41: "memory allocation overflow",
    0x51: "call to a zero-initialised internal function",
}


def revert_available(fork):
    """True if REVERT exists under ``fork`` (Byzantium and later).

    >>> revert_available("spurious"), revert_available("byzantium")
    (False, True)
    >>> revert_available("cancun")
    True
    """
    return FORKS.index(fork) >= FORKS.index("byzantium")


def _words(byte_count):
    return (byte_count + 31) // 32


def memory_cost(byte_count):
    """Total memory-expansion cost of growing memory to ``byte_count``.

    >>> memory_cost(0), memory_cost(32), memory_cost(64)
    (0, 3, 6)
    >>> memory_cost(32 * 512)          # quadratic term kicks in
    2048
    """
    w = _words(byte_count)
    return 3 * w + w * w // 512


def revert_gas(current_memory, offset, size):
    """Gas charged for ``REVERT(offset, size)``: expansion only, base 0.

    Returning nothing from empty memory is free, and so is returning a
    slice that already fits in memory:

    >>> revert_gas(0, 0, 0), revert_gas(64, 0, 64)
    (0, 0)
    >>> revert_gas(0, 0, 32)           # one fresh word
    3
    >>> revert_gas(32, 32, 32)         # grow from one word to two
    3
    >>> revert_gas(0, 0, 100)          # four words: 3*4 + 16//512
    12
    """
    if size == 0:
        return 0
    needed = offset + size
    if needed <= current_memory:
        return 0
    return memory_cost(needed) - memory_cost(current_memory)


def encode_error(message):
    """ABI-encode ``Error(string)`` revert data.

    >>> encode_error("nope")[:4].hex()
    '08c379a0'
    >>> len(encode_error("nope"))      # selector + offset + length + word
    100
    >>> encode_error("") == ERROR_SELECTOR + (32).to_bytes(32, "big") + bytes(32)
    True
    """
    raw = message.encode()
    padded = raw + bytes((-len(raw)) % 32)
    return (ERROR_SELECTOR + (32).to_bytes(32, "big")
            + len(raw).to_bytes(32, "big") + padded)


def encode_panic(code):
    """ABI-encode ``Panic(uint256)`` revert data.

    >>> encode_panic(0x11)[:4].hex(), len(encode_panic(0x11))
    ('4e487b71', 36)
    """
    return PANIC_SELECTOR + code.to_bytes(32, "big")


def decode_revert(data):
    """Human-readable summary of revert returndata.

    >>> decode_revert(encode_error("insufficient balance"))
    'Error: insufficient balance'
    >>> decode_revert(encode_panic(0x12))
    'Panic(0x12): division or modulo by zero'
    >>> decode_revert(b"")
    'reverted without a reason'
    >>> decode_revert(bytes.fromhex("deadbeef"))
    'custom error 0xdeadbeef'
    """
    if not data:
        return "reverted without a reason"
    if data[:4] == ERROR_SELECTOR and len(data) >= 68:
        length = int.from_bytes(data[36:68], "big")
        return "Error: " + data[68:68 + length].decode(errors="replace")
    if data[:4] == PANIC_SELECTOR and len(data) >= 36:
        code = int.from_bytes(data[4:36], "big")
        reason = PANIC_REASONS.get(code, "unknown panic")
        return f"Panic(0x{code:02x}): {reason}"
    return "custom error 0x" + data[:4].hex()


class Revert(Exception):
    """Raised by :func:`require`; carries the revert returndata."""

    def __init__(self, data):
        super().__init__(decode_revert(data))
        self.data = data


def require(condition, message):
    """Solidity-style ``require``: revert with ``Error(message)`` if false.

    >>> require(True, "unreachable") is None
    True
    >>> try:
    ...     require(False, "paused")
    ... except Revert as r:
    ...     decode_revert(r.data)
    'Error: paused'
    """
    if not condition:
        raise Revert(encode_error(message))


class Frame:
    """One call frame: a scratch copy of storage plus a gas budget.

    Writes land in the frame's copy. ``commit()`` merges them into the
    parent state; ``revert()`` discards them and refunds the gas that
    is left after paying for the returned slice.
    """

    def __init__(self, state, gas, fork="cancun"):
        self.parent = state
        self.storage = dict(state)
        self.gas = gas
        self.fork = fork
        self.memory_size = 0
        self.logs = []

    def write(self, key, value, gas_cost=100):
        """SSTORE-like write inside the frame.

        >>> f = Frame({"x": 1}, gas=1000)
        >>> f.write("x", 2)
        >>> f.storage["x"], f.gas
        (2, 900)
        """
        self.gas -= gas_cost
        self.storage[key] = value

    def commit(self):
        """RETURN/STOP path: keep the writes, refund leftover gas.

        >>> state = {"x": 1}
        >>> f = Frame(state, gas=1000)
        >>> f.write("x", 2)
        >>> f.commit()
        (True, b'', 900)
        >>> state
        {'x': 2}
        """
        self.parent.clear()
        self.parent.update(self.storage)
        return (True, b"", self.gas)

    def revert(self, data=b""):
        """REVERT path: roll back writes, return ``data``, refund gas.

        >>> state = {"x": 1}
        >>> f = Frame(state, gas=1000)
        >>> f.write("x", 2)
        >>> ok, out, refunded = f.revert(encode_error("no"))
        >>> ok, decode_revert(out)
        (False, 'Error: no')
        >>> state                      # the write is gone
        {'x': 1}
        >>> refunded                   # 900 left, minus 12 expansion (4 words)
        888

        Pre-Byzantium there is no REVERT: 0xfd is just an invalid
        opcode, which burns everything and returns nothing.

        >>> Frame({}, gas=1000, fork="spurious").revert(encode_error("no"))
        (False, b'', 0)
        """
        if not revert_available(self.fork):
            return (False, b"", 0)
        cost = revert_gas(self.memory_size, 0, len(data))
        return (False, data, max(0, self.gas - cost))

    def invalid(self):
        """Exceptional halt (INVALID / out of gas): no refund, no data.

        >>> state = {"x": 1}
        >>> f = Frame(state, gas=1000)
        >>> f.write("x", 2)
        >>> f.invalid()
        (False, b'', 0)
        >>> state
        {'x': 1}
        """
        return (False, b"", 0)


def gas_saved_vs_invalid(gas_left, data=b""):
    """Gas REVERT hands back that an invalid opcode would have burned.

    >>> gas_saved_vs_invalid(50_000)
    50000
    >>> gas_saved_vs_invalid(50_000, encode_error("paused"))
    49988
    """
    return gas_left - revert_gas(0, 0, len(data))


def bubble_up(inner_data):
    """What a caller does with a failed sub-call: re-revert with the
    same returndata so the original reason reaches the user.

    >>> decode_revert(bubble_up(encode_error("inner failed")))
    'Error: inner failed'
    >>> bubble_up(b"") == b""
    True
    """
    return inner_data


if __name__ == "__main__":
    state = {"balance": 100}
    frame = Frame(state, gas=50_000)
    frame.write("balance", 0)
    ok, data, refunded = frame.revert(encode_error("insufficient balance"))
    print("success:", ok)
    print("reason: ", decode_revert(data))
    print("state:  ", state, "(write rolled back)")
    print("refunded:", refunded, "of 50000 gas")
