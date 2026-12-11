# Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v   # unit tests, no privileges

sh tests/integration/host_mode.sh     # host mode on a veth pair in a private user+net namespace; no root needed
sh tests/integration/netns_mode.sh    # rootless Podman bridge, pasta and keep-id containers; needs the python:3.12-slim image
WANSHAPE_VM_IMAGE=cirros-0.6.2-x86_64-disk.img sh tests/integration/vm_mode.sh   # KVM guest on a tap, no root
sudo sh tests/integration/docker_mode.sh   # rootful Docker containers; needs root and Docker
sh tools/measure-profiles.sh [profile ...]  # what each profile does to an RTP-like stream
```

The integration tests measure real round-trip times with and without shaping, and check that everything is removed afterwards. CI runs all of them on GitHub Actions (`.github/workflows/ci.yml`).
