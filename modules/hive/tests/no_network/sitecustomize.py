"""Loaded first by the tools process the real-tools tests start. Every
connection to an address that is not this machine is refused, so nothing the
tools do in a test can reach Google, LinkedIn or anything else outside."""
import ipaddress
import socket

_connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex


def _refuse_unless_local(address):
    if isinstance(address, tuple) and address:
        host = str(address[0])
        try:
            local = ipaddress.ip_address(host.split("%")[0]).is_loopback
        except ValueError:
            local = host == "localhost"
        if not local:
            raise ConnectionRefusedError(
                f"the tools in this test connect to nothing off this machine: {host}")


def _connect_guarded(self, address):
    _refuse_unless_local(address)
    return _connect(self, address)


def _connect_ex_guarded(self, address):
    _refuse_unless_local(address)
    return _connect_ex(self, address)


socket.socket.connect = _connect_guarded
socket.socket.connect_ex = _connect_ex_guarded
