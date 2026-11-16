import os

from hostbox.host.sparse import vm_disk_line

GIB = 2**30


def disk(home, name="disk", size=30, written=4):
    folder = home / ".lima/hostbox"
    folder.mkdir(parents=True)
    with open(folder / name, "wb") as file:
        file.truncate(size * GIB)
        file.write(os.urandom(written * 2**20))
    return folder / name


def test_the_line_says_what_the_vm_holds_and_can_come_to_hold(tmp_path):
    disk(tmp_path)
    said = vm_disk_line(tmp_path, free=lambda _: 40 * GIB)
    assert said == (
        "hostbox's virtual machine holds 1 GiB of this Mac's disk, and as machines "
        "fill its pool it can come to hold 30 GiB, 29 GiB more. "
        "This Mac has 40 GiB free."
    )


def test_a_mac_with_less_free_than_the_vm_can_grow_is_told_to_free_space(tmp_path):
    disk(tmp_path, "diffdisk")
    said = vm_disk_line(tmp_path, free=lambda _: 23 * GIB)
    assert said.endswith(
        "This Mac has 23 GiB free. Free 6 GiB more on this Mac before its machines "
        "fill their disks: once the Mac's disk is full, "
        "the virtual machine cannot write."
    )


def test_no_vm_says_nothing(tmp_path):
    assert vm_disk_line(tmp_path) is None
