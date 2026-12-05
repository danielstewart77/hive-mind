"""Loaded first by the tools process the real-tools tests start. Every
connection to an address that is not this machine is refused, and so is every
lookup of a name that is not this machine and every datagram sent with sendto to another
address, so nothing the tools do in a test can reach Google, LinkedIn or
anything else outside. It covers Python only: a program that is not Python,
started by the tools, is not held by it (the tools start none in these tests)."""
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


_sendto, _getaddrinfo = socket.socket.sendto, socket.getaddrinfo


def _sendto_guarded(self, data, *args):
    _refuse_unless_local(args[-1])
    return _sendto(self, data, *args)


def _getaddrinfo_guarded(host, *args, **kwargs):
    if host not in (None, "", "localhost") and not _is_loopback(str(host)):
        raise OSError(
            f"the tools in this test look up nothing off this machine: {host}")
    return _getaddrinfo(host, *args, **kwargs)


def _is_loopback(host):
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


socket.socket.sendto = _sendto_guarded
socket.getaddrinfo = _getaddrinfo_guarded
socket.socket.connect = _connect_guarded
socket.socket.connect_ex = _connect_ex_guarded
