# jjx — Spin up K8s charms on Docker or Podman

jjx is an **experimental** test adapter for [Juju charms](https://canonical.com/juju/charms-architecture). It lets you run a charm's workload as a container, with the charm's integration tests acting like a Compose file.

jjx is primarily intended for Docker, with first-class support for Podman.

![jjx terminal demo](terminal.svg)

To be compatible with jjx, a K8s charm must use uv to manage its dependencies and have a dependency group called `integration`. jjx expects the integration tests to be located at `tests/integration` and use Jubilant with pytest-jubilant. For more detail about the expected structure, see [How to write integration tests for a charm](https://canonical.com/juju/docs/ops/latest/howto/write-integration-tests-for-a-charm/#write-your-tests).

**What's the point of jjx?**

*Speed* 💨

You can use jjx to quickly "run" a charm and play with its workload. No need to pack the charm or set up Juju.

**And what's the catch?**

The charm can't be too complex. If it requires storage, multiple units, or other charms, jjx might not work. The limitations are deliberately vague while jjx is a v0 tool.

## System requirements

- **[uv](https://docs.astral.sh/uv/getting-started/installation/)** — To install on Ubuntu, run `sudo snap install astral-uv --classic`.
- **[Docker](https://docs.docker.com/engine/install/)** or **[Podman](https://podman.io/)** — To install Docker on Ubuntu, run `sudo snap install docker`. To install Podman, run `sudo apt-get install podman`.

jjx picks the runtime automatically: Podman when it is installed, Docker otherwise. On a machine with both, pass `--docker` to use Docker instead.

By default, Docker commands require `sudo`, but jjx runs Docker commands as a regular user. To allow Docker commands, run `sudo usermod -aG docker $USER`, then log out and log in again.

### Podman: widen the id mapping

Rootless Podman maps container users into a subordinate-uid range (`100000–165535` by default). Charm workload images often chown files to UIDs outside that range, and the container then fails to start with `crun: setgroups: Invalid argument`. Widen the mapping to cover them:

```sh
sudo sed -i "/^$USER:/d" /etc/subuid /etc/subgid
echo "$USER:100000:1000001" | sudo tee -a /etc/subuid /etc/subgid >/dev/null
podman system migrate
```

This is the same widening jjx's CI performs for its Podman lane.

## Demo

```sh
# Grab a small K8s charm that requires a PostgreSQL database.
git clone https://github.com/dwilding/fastapi-demo-operator.git
cd fastapi-demo-operator/

# Run the workload.
uvx jjx
```

This runs the charm's integration tests and starts containers for the charm code, the workload, and a database. jjx stops the tests as soon as a test connects to the workload and passes, so you'll see:

> Not all tests ran. To run all tests, use 'jjx -e' instead.

We'll try `jjx -e` later in the demo.

For now, open a second terminal and play with the workload:

```sh
curl http://127.220.1.1:8000/names  # returns {"names":{"1":"elephant"}}
curl -X POST -d 'name=frog' http://127.220.1.1:8000/addname/
curl http://127.220.1.1:8000/names  # returns {"names":{"1":"elephant","2":"frog"}}
```

For more detail about the workload, see [Study your application](https://canonical.com/juju/docs/ops/latest/tutorial/from-zero-to-hero-write-your-first-kubernetes-charm/study-your-application/) in the *zero to hero* K8s charm tutorial. Our charm is based on that tutorial.

> [!TIP]
> You can use [borescope](https://github.com/tonyandrewmeyer/borescope) to probe the workload:
>
> ```sh
> uvx borescope --socket .jjx/socket
> ```
>
> This gives you a prompt that feels like bash and has first-class support for Pebble commands. For example:
>
> <pre>
> <b>pebble:/#</b> ps
> <b>PID</b> TTY     <b>TIME</b> <b>CMD</b>
>   1 ?   00:00:00 pebble
>  17 ?   00:00:00 uvicorn
> <b>pebble:/#</b> services
> <b>SERVICE</b>  <b>STARTUP</b>  <b>CURRENT</b>
> fastapi  enabled  active
> </pre>
>
> For more detail, see [Command reference](https://borescope.dev/docs/reference-commands.html) in the borescope docs.

Next, press Ctrl-C in your first terminal. This stops and removes all containers.

Then run the workload again, this time with the full suite of integration tests:

```sh
uvx jjx -e
```

This includes tests that deploy [COS Lite](https://charmhub.io/cos-lite) and integrate the charm with Grafana, Prometheus, and Loki. The output of jjx shows how to access these apps.

Finally, open Grafana and Prometheus in your browser and explore the available data. For ideas, see [Inspect the Grafana dashboard](https://canonical.com/juju/docs/ops/latest/tutorial/from-zero-to-hero-write-your-first-kubernetes-charm/observe-your-charm-with-cos-lite/#inspect-the-grafana-dashboard) and [Inspect metrics in Prometheus](https://canonical.com/juju/docs/ops/latest/tutorial/from-zero-to-hero-write-your-first-kubernetes-charm/observe-your-charm-with-cos-lite/#inspect-metrics-in-prometheus) in the *zero to hero* tutorial.

## Usage

### Run the workload

In the charm dir:

```text
uvx jjx
```

This runs the charm's integration tests and starts a container for the workload. The workload stays running until you press Ctrl-C.

The tests must try to deploy a `.charm` file along with a workload image. See [How jjx works](#how-jjx-works).

For jjx to show the workload's address, a passing test must connect to the workload. For example, see [test_app_add_name](https://github.com/dwilding/fastapi-demo-operator/blob/main/tests/integration/test_charm.py) in our demo charm's tests. By default, jjx immediately stops the tests if a test connects to the workload and passes. To request all tests, run `uvx jjx -e` instead of `uvx jjx`.

On a machine with both Docker and Podman, pass `--docker` to run the workload with Docker instead of Podman:

```text
uvx jjx --docker
```

### Run the workload in the background

In the charm dir:

```text
uvx jjx -d
```

This does the same thing as `uvx jjx`, except the command exits and the workload stays running.

To stop the workload:

```text
uvx jjx down
```

## How jjx works

The `jjx` Python package provides a `juju` command that is partially compatible with the real `juju` command. `uvx jjx` in a charm dir runs the charm's integration tests with jjx's `juju` command in scope.

When the tests try to deploy a `.charm` file along with a workload image, `juju` starts a container for the charm code. `juju` also starts a container for the workload and injects Pebble into the container. The charm code has access to the Pebble socket, as Ops expects.

Other Jubilant methods are handled by `juju` and routed to the charm code. For example, if a test calls `Juju.config()`, `juju` executes the charm code with its environment configured as a config-changed event. Ops recognizes the event and the charm code is able to apply the change using Pebble methods.

If the tests try to deploy the following charms/bundles, `juju` starts extra containers and mocks remote units.

| Supported charm/bundle | Extra containers |
| --- | --- |
| [postgresql-k8s](https://charmhub.io/postgresql-k8s) | [postgres](https://hub.docker.com/_/postgres) |
| [cos-lite](https://charmhub.io/cos-lite) | [grafana](https://hub.docker.com/r/grafana/grafana), [prometheus](https://hub.docker.com/r/prom/prometheus), [loki](https://hub.docker.com/r/grafana/loki) |

From the perspective of the charm and its tests, everything is real. The mocked parts are Juju, the cloud, and other charms.

## Command reference

```text
Run a charm's workload, using the charm's integration tests:
  jjx [options]

Options:
  -d                Run the workload in the background
  -e                Request all tests; don't stop if a test connects to the workload and passes
  --until <test>    Request all tests up to and including <test>
  --stable <port>   Request all tests and publish workload port <port> at 127.220.0.1:<port>

Stop a workload that is running in the background:
  jjx down

Other commands:
  jjx help
  jjx version
```
