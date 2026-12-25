import httpx
import pytest
from hostbox_sdk import Exit, HostUnavailable, Output

from hostbox.runtime.fake import INTERLEAVED


def test_stop_start_suspend_resume_and_list(hb):
    machine = hb.create(name="t", metadata={"k": "v"})
    assert machine.stop(timeout_seconds=0).state == "stopped"
    assert machine.stop().state == "stopped"
    assert machine.start().state == "running"
    assert machine.suspend().state == "suspended"
    assert machine.resume().state == "running"
    hb.create(name="u")
    assert [m.name for m in hb.list()] == ["u", "t"]
    assert [m.name for m in hb.list(metadata={"k": "v"})] == ["t"]
    assert hb.list(state="stopped") == []


def test_exec_streams_the_output_then_the_exit(hb):
    *output, end = hb.create().exec_stream(INTERLEAVED)
    assert output == [Output("stdout", "one\n"), Output("stderr", "two\n"),
                      Output("stdout", "three\n")]  # fmt: skip
    assert isinstance(end, Exit) and end.exit_code == 0


def test_a_stream_cut_before_its_exit_raises_and_is_not_sent_again(hb):
    machine, sent = hb.create(), []

    def cut(request):
        sent.append(request)
        text = 'event: stdout\ndata: {"data": "partial"}\n\n'
        return httpx.Response(200, text=text)

    hb.http = httpx.Client(base_url="http://cut", transport=httpx.MockTransport(cut))
    got = machine.exec_stream("true")
    assert next(got) == Output("stdout", "partial")
    with pytest.raises(HostUnavailable) as lost:
        next(got)
    assert not lost.value.retryable and len(sent) == 1


def test_a_file_written_reads_back_byte_for_byte(hb):
    machine, data = hb.create(), bytes(range(256)) * 300
    put = machine.write_file("/data/home/a/b.bin", data, parents=True)
    assert put == {"path": "/data/home/a/b.bin", "size": len(data)}
    assert machine.read_file("/data/home/a/b.bin") == data


def test_a_snapshot_makes_a_machine_and_a_fork_copies_the_disk(hb):
    parent = hb.create(name="p")
    parent.exec("echo kept > /data/file")
    saved = parent.stop().save_snapshot("saved")
    assert (saved.name, saved.state) == ("saved", "ready")
    child = hb.create(name="c", snapshot_id=saved.id)
    assert child.exec("cat /data/file").stdout == "kept\n"
    kids = parent.fork("kid", count=2)
    assert [k.name for k in kids] == ["kid-1", "kid-2"]
    assert {k.state for k in kids} == {"stopped"}
    assert kids[1].start().exec("cat /data/file").stdout == "kept\n"
