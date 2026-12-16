import pytest

from freefall.cli import _host_is_loopback, build_parser


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]", "127.0.0.2"])
def test_loopback_hosts_are_allowed(host):
    assert _host_is_loopback(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "example.com", "::"])
def test_other_hosts_are_not_loopback(host):
    assert not _host_is_loopback(host)


def test_serve_refuses_a_remote_host(capsys):
    args = build_parser().parse_args(["serve", "--host", "0.0.0.0"])
    assert args.func(args) == 2
    assert "refusing to listen" in capsys.readouterr().err


def test_allow_remote_flag_parses():
    args = build_parser().parse_args(["serve", "--host", "0.0.0.0", "--allow-remote"])
    assert args.allow_remote
