"""Telnet console configuration for IOS, VPCS and raw command sequences."""

import re
import telnetlib
import time

GNS_VM = "192.168.127.131"
ROUTER_INITIALIZATION_TIMEOUT = 600
ROUTER_CONSOLE_POLL_TIMEOUT = 5
ROUTER_COMMAND_TIMEOUT = 30
ROUTER_SAVE_TIMEOUT = 120
ROUTER_CONNECT_RETRY_INTERVAL = 2

IOS_USER_PROMPT = re.compile(rb"(?m)^[^\r\n()]+>\s*$")
IOS_PRIVILEGED_PROMPT = re.compile(rb"(?m)^[^\r\n()]+#\s*$")
IOS_CONFIG_PROMPT = re.compile(rb"(?m)^[^\r\n]+\(config[^)]*\)#\s*$")
IOS_DESTINATION_PROMPT = re.compile(rb"Destination filename \[[^]]+\]\?")
IOS_SAVE_ACK = re.compile(rb"(?im)^[ \t]*(?:\[OK\][ \t\r]*$|\d+ bytes copied\b)")
IOS_SAVE_ERROR = re.compile(
    rb"(?im)^[ \t]*(?:%[ \t]*(?:Error|Invalid|Incomplete|Ambiguous|Authorization|Configuration failed)\b"
    rb"|\[FAILED\])"
)
IOS_ERROR_PATTERNS = (
    "% Invalid input",
    "% Incomplete command",
    "% Ambiguous command",
    "% Authorization failed",
    "% Bad IP address",
    "% Configuration failed",
    "% Error",
)


class RouterConfigError(RuntimeError):
    """Raised when IOS does not accept, save, or verify a router configuration."""


def router_initialize(
    tn,
    timeout=ROUTER_INITIALIZATION_TIMEOUT,
    poll_timeout=ROUTER_CONSOLE_POLL_TIMEOUT,
):
    deadline = time.monotonic() + timeout
    attempt = 0
    while time.monotonic() < deadline:
        attempt += 1
        try:
            remaining = deadline - time.monotonic()
            idx, _, output = tn.expect([
                b"initial configuration dialog",
                b"Press RETURN to get started",
                IOS_USER_PROMPT,
                IOS_PRIVILEGED_PROMPT,
                b"Password:",
                b"--More--",
                b"Switch>",
                b"Switch#",
                b"Would you like to terminate autoinstall?"
            ], timeout=max(0.1, min(poll_timeout, remaining)))

            if idx in (3, 7):
                return True
            if idx == 0:
                tn.write(b"no\r\n")
            elif idx in (1, 4):
                tn.write(b"\r\n")
            elif idx in (2, 6):
                tn.write(b"enable\r\n")
            elif idx == 5:
                tn.write(b" \r\n")
            elif idx == 8:
                tn.write(b"yes\r\n")
            elif not output:
                # A return sent before IOS opens its console may have been discarded.
                tn.write(b"\r\n")
        except Exception as e:
            print(f"[DEBUG] Attempt {attempt}: exception: {e}")
        time.sleep(0.5)
    return False


def config_raw(port, commands, host=GNS_VM, line_ending="\n"):
    tn = telnetlib.Telnet(host, port)
    time.sleep(1)
    try:
        for command in commands:
            tn.write(command.encode() + line_ending.encode())
            time.sleep(0.5)
    finally:
        tn.close()


def _decode_console_output(output):
    return output.decode("utf-8", errors="ignore") if output else ""


def _raise_for_ios_errors(output, command):
    text = _decode_console_output(output)
    for pattern in IOS_ERROR_PATTERNS:
        if pattern.lower() in text.lower():
            raise RouterConfigError(
                f"IOS 拒绝命令 {command!r}: {text.strip()}"
            )


def _send_ios_command(tn, command, prompt, timeout=ROUTER_COMMAND_TIMEOUT):
    tn.write(command.encode() + b"\r\n")
    index, _, output = tn.expect([prompt], timeout=timeout)
    if index < 0:
        text = _decode_console_output(output).strip()
        raise RouterConfigError(
            f"等待命令 {command!r} 的 IOS 提示符超时；最后输出: {text!r}"
        )
    _raise_for_ios_errors(output, command)


def _save_ios_config(tn):
    command = "copy running-config startup-config"
    tn.write(command.encode() + b"\r\n")
    # Startup may leave earlier prompts in the console buffer. Wait for a save
    # acknowledgement so stopping the VM cannot interrupt filename confirmation.
    patterns = [IOS_DESTINATION_PROMPT, IOS_SAVE_ACK, IOS_SAVE_ERROR]
    index, _, transcript = tn.expect(patterns, timeout=ROUTER_SAVE_TIMEOUT)
    if index == 0:
        tn.write(b"\r\n")
        index, _, output = tn.expect(patterns, timeout=ROUTER_SAVE_TIMEOUT)
        transcript += output
    _raise_for_ios_errors(transcript, command)
    if index != 1:
        detail = _decode_console_output(transcript).strip()
        raise RouterConfigError(f"未收到 IOS 保存 startup-config 的成功确认: {detail}")
    index, _, output = tn.expect([IOS_PRIVILEGED_PROMPT], timeout=ROUTER_SAVE_TIMEOUT)
    _raise_for_ios_errors(output, command)
    if index < 0:
        raise RouterConfigError("IOS 确认保存 startup-config 后未返回特权模式提示符")


def _connect_router_console(host, port, timeout=ROUTER_INITIALIZATION_TIMEOUT):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            return telnetlib.Telnet(host, port, timeout=ROUTER_COMMAND_TIMEOUT)
        except OSError as exc:
            last_error = exc
            time.sleep(ROUTER_CONNECT_RETRY_INTERVAL)
    raise RouterConfigError(
        f"等待路由器 Console {host}:{port} 可连接超时: {last_error}"
    )


def config_router(port, commands, host=GNS_VM, *, save=True):
    tn = _connect_router_console(host, port)
    time.sleep(1)
    try:
        tn.write(b"\r\n")
        if not router_initialize(tn):
            raise RouterConfigError("等待 IOS 特权模式提示符超时，未下发配置")

        _send_ios_command(tn, "terminal length 0", IOS_PRIVILEGED_PROMPT)
        # Console scripts supply their own mode transitions, including vlan database.
        console_script = bool(commands and commands[0].strip().lower() == "enable")
        if console_script:
            script_prompt = re.compile(
                rb"(?m)^[^\r\n()]+(?:\((?:config[^)]*|vlan)\))?#\s*$"
            )
            for cmd in commands:
                _send_ios_command(tn, cmd, script_prompt)
        else:
            _send_ios_command(tn, "configure terminal", IOS_CONFIG_PROMPT)
            for cmd in commands:
                _send_ios_command(tn, cmd, IOS_CONFIG_PROMPT)

        _send_ios_command(tn, "end", IOS_PRIVILEGED_PROMPT)
        if save:
            _save_ios_config(tn)
        print("[OK] Router 配置命令已应用" + ("并执行保存" if save else "（未保存）"))
    finally:
        tn.close()
