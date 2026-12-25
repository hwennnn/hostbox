import io
import tarfile

from hostbox.egress import docker as egress


def test_a_machine_network_is_internal_a_29_and_its_bridge_has_no_address():
    body = egress.network_body("hostbox-m-a", 8191, {"hostbox.machine": "m-a"})
    assert body["Internal"] is True
    assert body["Options"]["com.docker.network.bridge.inhibit_ipv4"] == "true"
    assert body["IPAM"]["Config"] == [
        {"Subnet": "10.201.255.248/29", "Gateway": "10.201.255.249"}
    ]
    assert egress.addresses(0)[2:] == ("10.201.0.2", "10.201.0.3")


def test_every_bridge_carries_the_prefix_the_firewall_table_matches():
    last = egress.network_body("n", 8191, {})["Options"][egress.BRIDGE]
    out = egress.out_body("0" * 36)["Options"][egress.BRIDGE]
    for name in (last, out):
        assert name.startswith("hostbox-") and len(name) <= 15


def test_a_new_network_takes_the_first_free_subnet_and_none_past_the_range():
    networks = [
        {"IPAM": {"Config": [{"Subnet": "10.201.0.0/29"}]}},
        {"IPAM": {"Config": None}},
        {"IPAM": {"Config": [{"Subnet": "172.17.0.0/16"}, {"Gateway": "x"}]}},
    ]
    assert egress.free_index(networks) == 1
    full = [{"IPAM": {"Config": [{"Subnet": egress.addresses(i)[0]}]}}
            for i in range(8192)]  # fmt: skip
    assert egress.free_index(full) is None


def test_the_policy_names_each_machine_by_the_proxy_and_guest_addresses():
    labels = {"hostbox.machine": "m-a", egress.HOSTS: '["pypi.org"]'}
    network = egress.network_body("hostbox-m-a", 0, labels)
    assert egress.policy([network]) == [
        {"local": "10.201.0.2", "peer": "10.201.0.3", "machine": "m-a",
         "hosts": ["pypi.org"]}
    ]  # fmt: skip


def test_the_proxy_restarts_by_itself_on_its_route_out_and_publishes_nothing():
    host = egress.create_body("ours", "img", "hostbox-egress-ours")["HostConfig"]
    assert host["RestartPolicy"] == {"Name": "unless-stopped"}
    assert host["NetworkMode"] == "hostbox-egress-ours"
    assert (host["PortBindings"], host["PublishAllPorts"]) == ({}, False)


def test_the_resolver_helper_may_change_only_the_guests_network():
    body = egress.deny_dns_body("img", "hostbox-m-a", "ours")
    host = body["HostConfig"]
    assert host["NetworkMode"] == "container:hostbox-m-a"
    assert (host["CapDrop"], host["CapAdd"]) == (["ALL"], ["NET_ADMIN"])
    assert body["Cmd"][3:] == ["prohibit", "127.0.0.11/32", "table", "local"]


def test_the_package_carries_the_proxy_and_its_dockerfile():
    with tarfile.open(fileobj=io.BytesIO(egress.context())) as tar:
        names = set(tar.getnames())
    assert {"Dockerfile", "proxy.py", "control.py", "__main__.py"} <= names
    assert egress.tag().startswith("hostbox-egress:")


def test_a_new_network_skips_every_29_an_existing_network_covers():
    def on(*subnets):
        return [{"IPAM": {"Config": [{"Subnet": s} for s in subnets]}}]

    assert egress.free_index(on("10.201.0.0/24")) == 32
    assert egress.free_index(on("10.201.0.0/29", "10.201.0.12/30")) == 2
    assert egress.free_index(on("10.200.0.0/15")) is None
    assert egress.free_index(on("10.0.0.0/8")) is None
    assert egress.free_index(on("10.201.255.0/24", "10.201.0.0/17")) == 4096
