"""read_prompt decides completion; it must stay strict while scaling linearly."""

import asyncio
import re
import time

import pytest

from pnetlab_mcp_server import execution
from pnetlab_mcp_server.execution import ExecutionError, TextExecution
from pnetlab_mcp_server.models import CommandResult


class Stream:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.written = []

    async def read(self, _size):
        if not self.chunks:
            await asyncio.Event().wait()
        return self.chunks.pop(0)

    def write(self, data):
        self.written.append(data)


def runner(command="show run"):
    result = CommandResult(execution_id="t", lab_path="/a.unl", node_id=1, command=command,
                           started_at="now", timeout_seconds=5)
    run = TextExecution(None, result)
    run.prompt = re.compile(r"(?:^|\n)R1[>#]\s*\Z")
    return run


async def capture(chunks, command="show run"):
    run, stream = runner(command), Stream(chunks)
    await asyncio.wait_for(run.read_prompt(stream, stream, capture=True), 5)
    run.result.transport = "telnet"
    run.finish()
    return run.result, stream


def split(text, size=4096):
    return [text[i:i + size] for i in range(0, len(text), size)]


async def test_large_output_is_cleaned_in_linear_work(monkeypatch):
    body = "interface Ethernet0/0\r\n ip address 10.0.0.1 255.255.255.0\r\n" * 14000
    work = []
    original = execution.clean_terminal
    monkeypatch.setattr(execution, "clean_terminal",
                        lambda text: work.append(len(text)) or original(text))
    result, _ = await capture(split("show run\r\n" + body + "R1#"))
    assert result.raw_output == "show run\r\n" + body + "R1#"
    assert result.output == body.replace("\r\n", "\n").rstrip()
    assert sum(work) < 6 * len(body)


@pytest.mark.parametrize("chunks", [
    # The prompt text inside output, or without an echo, never completes a command.
    ["show run\r\nbanner R1# text\r\n"],
    ["unrelated\r\nR1#"],
    # A long line that merely ends like the prompt is output, not the prompt.
    ["show run\r\n" + "x" * 9000 + "R1#"],
    # The echo was erased again before the line was submitted.
    ["show run" + "\b \b" * 8 + "\r\nR1#"],
])
async def test_output_resembling_completion_does_not_complete(chunks):
    run, stream = runner(), Stream(chunks)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(run.read_prompt(stream, stream, capture=True), 0.4)


async def test_pager_is_answered_once_per_page_even_when_split():
    page = "line\r\n" * 2000
    erase = "\b" * 8 + " " * 8 + "\b" * 8
    result, stream = await capture(
        ["show run\r\n", *split(page), "--Mo", "re--", erase, *split(page), "--More--",
         erase, "end\r\nR", "1#"])
    assert stream.written == [" ", " "]
    assert result.output.count("line") == 4000 and result.output.endswith("end")
    assert "More" not in result.output


async def test_output_limit_keeps_the_received_prefix(monkeypatch):
    monkeypatch.setattr(execution, "MAX_OUTPUT_BYTES", 5000)
    run, stream = runner(), Stream(split("show run\r\n" + "y" * 9000))
    with pytest.raises(ExecutionError) as caught:
        await run.read_prompt(stream, stream, capture=True)
    assert caught.value.status == "output_limit" and run.result.truncated
    run.finish()
    assert len(run.result.raw_output) == 5000


@pytest.mark.parametrize("tail", [
    "x" * 5000 + "\r\n description link-to-R1#",
    "y" * (execution.PROMPT_WINDOW - 3) + "R1#",
])
async def test_prompt_text_at_the_end_of_a_long_line_is_not_a_prompt(tail):
    run, stream = runner(), Stream(["show run\r\n", *split(tail)])
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(run.read_prompt(stream, stream, capture=True), 0.4)


async def test_prompt_followed_by_long_blank_padding_completes():
    result, _ = await capture(["show run\r\n", *split("ok\r\n" * 3000), "R1#" + " " * 6000])
    assert result.output.endswith("ok")


@pytest.mark.parametrize("raw,clean", [
    ("--More--" + "\b" * 8 + " " * 8 + "\b" * 8 + "next", "next"),
    ("\b\bab\bc", "ac"), ("a\n\bb", "a\nb"), ("plain", "plain"),
])
def test_backspace_runs_erase_what_they_overwrite(raw, clean):
    assert execution.clean_terminal(raw) == clean


@pytest.mark.parametrize("passes", range(7))
async def test_cancel_is_not_lost_when_output_arrives_with_it(passes):
    """The check that the prompt stays last must never swallow a deadline or a cancel."""
    arrival = asyncio.get_running_loop().create_future()
    replies = ["show run\r\nok\r\nR1#", arrival]

    class Racing(Stream):
        async def read(self, _size):
            if not replies:
                await asyncio.Event().wait()
            reply = replies.pop(0)
            return reply if isinstance(reply, str) else await reply

    run, stream = runner(), Racing([])
    task = asyncio.create_task(run.read_prompt(stream, stream, capture=True))
    while len(replies):
        await asyncio.sleep(0)
    await asyncio.sleep(0.01)
    arrival.set_result("late")
    for _ in range(passes):
        await asyncio.sleep(0)
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=1)
    task.cancel()
    assert done and task.cancelled()


def test_long_backspace_runs_stay_linear():
    started = time.perf_counter()
    erased = "x" * 200_000 + "\b" * 200_000
    assert execution.clean_terminal("start\n" + erased + "end") == "start\nend"
    assert time.perf_counter() - started < 2
