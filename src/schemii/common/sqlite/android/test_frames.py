"""Offline v1 codec checks against independent Node wire answers and Unix streams."""

from __future__ import annotations

import array
import base64
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from typing import Any
from unittest import TestCase

from .frames import (
    ProtocolError,
    decode_frame,
    encode_frame,
    pack_value,
    receive_frame,
    unpack_value,
)


def framed(body: bytes) -> bytes:
    return len(body).to_bytes(4, "big") + body


class ScalarTests(TestCase):
    def test_python_and_node_agree_on_wire_bytes_and_decoded_types(self):
        values = [
            None,
            False,
            True,
            0,
            -1,
            -(1 << 63),
            (1 << 63) - 1,
            0.0,
            -0.0,
            5e-324,
            sys.float_info.max,
            1 + sys.float_info.epsilon,
            "e\u0301 🎏\x00",
            b"\x00\xfe\xff\x80",
        ]
        document = {
            "v": 1,
            "values": list(map(pack_value, values)),
            "seq": (1 << 53) - 1,
        }
        fixture = Path(__file__).resolve().parents[5] / "testing/android-frames.mjs"
        output = subprocess.check_output(
            ["node", str(fixture)], input=encode_frame(document), timeout=3
        )
        answers = json.loads(output)
        decoded = decode_frame(bytes.fromhex(answers["frame"]))
        self.assertEqual(decoded, document)
        for tagged, expected in zip(decoded["values"], values, strict=True):
            actual = unpack_value(tagged)
            self.assertIs(type(actual), type(expected))
            self.assertEqual(actual, expected)
            if type(actual) is float and type(expected) is float:
                self.assertEqual(actual.hex(), expected.hex())
        for malformed in answers["malformed"]:
            with (
                self.subTest(malformed=malformed[:60]),
                self.assertRaises(ProtocolError),
            ):
                decode_frame(bytes.fromhex(malformed))

    def test_value_limits_count_decoded_bytes(self):
        for value in ("é" * 32768, b"x" * 65536, "", b""):
            self.assertEqual(unpack_value(pack_value(value)), value)
        large_text = "é" * 32768 + "x"
        large_blob = b"x" * 65537
        for invalid in (
            large_text,
            large_blob,
            "\udfff",
            1 << 63,
            -(1 << 63) - 1,
            float("inf"),
            float("nan"),
            bytearray(b"x"),
            object(),
        ):
            with self.assertRaises(ProtocolError):
                pack_value(invalid)
        for tagged in (
            ["text", large_text],
            ["blob", base64.b64encode(large_blob).decode("ascii")],
        ):
            with self.assertRaises(ProtocolError):
                unpack_value(tagged)

    def test_reject_noncanonical_or_ambiguous_values(self):
        for tagged in (
            None,
            (),
            ("null",),
            [],
            [None],
            ["unknown", "a"],
            ["null", None],
            ["text"],
            ["text", 0],
            ["text", "\ud800"],
            ["bool", 1],
            ["bool", "true"],
            ["integer", True],
            ["integer", 1],
            ["integer", "-0"],
            ["integer", "+1"],
            ["integer", "01"],
            ["integer", "1٢"],
            ["integer", str(1 << 63)],
            ["integer", str(-(1 << 63) - 1)],
            ["real", "7FF0000000000000"],
            ["real", "7ff0000000000000"],
            ["real", "7ff8000000000001"],
            ["real", "3FF0000000000000"],
            ["real", "ff"],
            ["blob", "/w"],
            ["blob", "/x=="],
            ["blob", "/w==\n"],
            ["blob", "é"],
        ):
            with self.subTest(tagged=tagged), self.assertRaises(ProtocolError):
                unpack_value(tagged)


class FrameTests(TestCase):
    def test_exact_frame_size_and_depth_boundaries(self):
        document = {"x": "a" * ((8 << 20) - len(b'{"x":""}'))}
        frame = encode_frame(document)
        self.assertEqual(len(frame), (8 << 20) + 4)
        self.assertEqual(decode_frame(frame), document)
        with self.assertRaises(ProtocolError):
            encode_frame({"x": document["x"] + "!"})

        nested = '{"x":' + "[" * 63 + "0" + "]" * 63 + "}"
        self.assertEqual(
            encode_frame(decode_frame(framed(nested.encode()))), framed(nested.encode())
        )
        too_deep = '{"x":' + nested + "}"
        with self.assertRaises(ProtocolError):
            encode_frame(json.loads(too_deep))
        with self.assertRaises(ProtocolError):
            decode_frame(framed(too_deep.encode()))

    def test_strict_json_both_directions(self):
        for body in (
            b"",
            b"[]",
            b"null",
            b"{}{}",
            b'{"s":"\xff"}',
            b'{"s":"\x00"}',
            "{}".encode("utf-16-le"),
            b'{"\\udfff":0}',
            b'{"n":NaN}',
            b'{"n":Infinity}',
            b'{"n":-Infinity}',
            b'{"n":-0}',
            b'{"n":1e0}',
            b'{"n":-9007199254740992}',
            b'{"n":' + b"1" * 5000 + b"}",
            b'{"x":' + b"[" * 2000 + b"0" + b"]" * 2000 + b"}",
        ):
            with self.subTest(body=body[:60]), self.assertRaises(ProtocolError):
                decode_frame(framed(body))
        invalid: tuple[Any, ...] = (
            [],
            {1: 0},
            {"\ud800": 1},
            {"x": "\udfff"},
            {"x": ()},
            {"x": b""},
            {"x": 1.0},
            {"x": float("nan")},
            {"x": 1 << 53},
            {"x": -(1 << 53)},
        )
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ProtocolError):
                encode_frame(value)

    def test_stream_boundaries_and_early_refusal(self):
        sender, receiver = socket.socketpair()
        with sender, receiver:
            sender.sendall(framed(b"{}") + framed(b'{"x":1}'))
            sender.shutdown(socket.SHUT_WR)
            self.assertEqual(receive_frame(receiver), {})
            self.assertEqual(receive_frame(receiver), {"x": 1})
        for size in (0, (8 << 20) + 1, 0xFFFFFFFF):
            sender, receiver = socket.socketpair()
            with sender, receiver:
                sender.sendall(size.to_bytes(4, "big") + b"x")
                sender.shutdown(socket.SHUT_WR)
                with self.assertRaises(ProtocolError):
                    receive_frame(receiver)
                self.assertEqual(receiver.recv(1), b"x")
        for partial in (b"", b"\0\0", framed(b"{}")[:-1]):
            sender, receiver = socket.socketpair()
            with sender, receiver:
                sender.sendall(partial)
                sender.shutdown(socket.SHUT_WR)
                with self.assertRaises(ProtocolError):
                    receive_frame(receiver)
                with self.assertRaises(ProtocolError):
                    decode_frame(partial)

    def test_other_ancillary_data_is_rejected(self):
        sender, receiver = socket.socketpair()
        with sender, receiver:
            receiver.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            sender.sendall(framed(b"{}"))
            sender.shutdown(socket.SHUT_WR)
            with self.assertRaises(ProtocolError):
                receive_frame(receiver)

    def test_unexpected_descriptors_rejected_and_released_in_header_or_body(self):
        frame = framed(b"{}")
        for offset in (0, 3, 4, 5):
            sender, receiver = socket.socketpair()
            read_fd, write_fd = os.pipe()
            with (
                self.subTest(offset=offset),
                sender,
                receiver,
                os.fdopen(read_fd, "rb") as pipe,
            ):
                with os.fdopen(write_fd, "wb"):
                    rights = array.array("i", [write_fd] * 8)
                    sender.sendall(frame[:offset])
                    sender.sendmsg(
                        [frame[offset : offset + 1]],
                        [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)],
                    )
                    sender.sendall(frame[offset + 1 :])
                sender.shutdown(socket.SHUT_WR)
                with self.assertRaises(ProtocolError):
                    receive_frame(receiver)
                # While both sockets remain live, EOF requires every writer to be gone.
                os.set_blocking(read_fd, False)
                self.assertEqual(pipe.read(1), b"")
