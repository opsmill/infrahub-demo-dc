"""Tasks for the infrahub-demo-dc project."""

import os
import sys
import time
from pathlib import Path

from invoke import Context, Exit, task  # type: ignore[import-not-found]
from rich import box  # type: ignore[import-not-found]
from rich.console import Console  # type: ignore[import-not-found]
from rich.panel import Panel  # type: ignore[import-not-found]
from rich.progress import (  # type: ignore[import-not-found]
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table  # type: ignore[import-not-found]

console = Console()


INFRAHUB_VERSION = os.getenv("INFRAHUB_VERSION", "stable")
INFRAHUB_ENTERPRISE = os.getenv("INFRAHUB_ENTERPRISE", "false").lower() == "true"
INFRAHUB_SERVICE_CATALOG = os.getenv("INFRAHUB_SERVICE_CATALOG", "false").lower() == "true"
# Build the service catalog image from this checkout instead of pulling the published one,
# and bind-mount its sources for live editing.
INFRAHUB_SERVICE_CATALOG_BUILD = os.getenv("INFRAHUB_SERVICE_CATALOG_BUILD", "false").lower() == "true"
INFRAHUB_GIT_LOCAL = os.getenv("INFRAHUB_GIT_LOCAL", "false").lower() == "true"
MAIN_DIRECTORY_PATH = Path(__file__).parent
INFRAHUB_PROJECT_NAME = os.getenv("INFRAHUB_PROJECT_NAME", MAIN_DIRECTORY_PATH.name)


# Download compose file and use with override
def get_compose_command(local_build: bool = False) -> str:
    """Generate docker compose command with override support.

    Supports layered compose files:
    1. docker-compose.yml (base, downloaded or local)
    2. docker-compose.override.yml (committed overrides, uses env vars for ports)
    3. docker-compose.catalog-dev.yml, only with ``local_build``: builds the service catalog
       image from this checkout and mounts its sources

    The project name is controlled by INFRAHUB_PROJECT_NAME env var,
    defaulting to the directory name.
    """
    local_compose_file = MAIN_DIRECTORY_PATH / "docker-compose.yml"
    override_file = MAIN_DIRECTORY_PATH / "docker-compose.override.yml"
    catalog_dev_file = MAIN_DIRECTORY_PATH / "docker-compose.catalog-dev.yml"

    base_cmd = f"docker compose -p {INFRAHUB_PROJECT_NAME}"
    extra_files = ""
    if override_file.exists():
        extra_files += f" -f {override_file}"
    if local_build and catalog_dev_file.exists():
        extra_files += f" -f {catalog_dev_file}"

    # If we have a local docker-compose.yml, use it directly
    if local_compose_file.exists():
        return f"{base_cmd} -f {local_compose_file}{extra_files}"

    # Fall back to downloading from infrahub.opsmill.io
    if INFRAHUB_ENTERPRISE:
        base_url = f"https://infrahub.opsmill.io/enterprise/{INFRAHUB_VERSION}"
    else:
        base_url = f"https://infrahub.opsmill.io/{INFRAHUB_VERSION}"

    return f"curl -s {base_url} | {base_cmd} -f -{extra_files}"


def get_compose_source() -> str:
    """Get a human-readable description of the compose file source."""
    local_compose_file = MAIN_DIRECTORY_PATH / "docker-compose.yml"
    if local_compose_file.exists():
        return "Local (docker-compose.yml)"

    edition = "Enterprise" if INFRAHUB_ENTERPRISE else "Community"
    return f"infrahub.opsmill.io ({edition} {INFRAHUB_VERSION})"


COMPOSE_COMMAND = get_compose_command()
COMPOSE_SOURCE = get_compose_source()
CURRENT_DIRECTORY = Path(__file__).resolve()
DOCUMENTATION_DIRECTORY = CURRENT_DIRECTORY.parent / "docs"


@task(name="list")
def list_tasks(context: Context) -> None:
    """List all available invoke tasks with descriptions."""
    import inspect

    current_module = inspect.getmodule(inspect.currentframe())

    tasks_info = []

    # Get all task objects from the current module
    for name, obj in inspect.getmembers(current_module):
        if hasattr(obj, "__wrapped__") or (hasattr(obj, "__class__") and "Task" in obj.__class__.__name__):
            display_name = getattr(obj, "name", name)
            if display_name.startswith("_"):
                continue
            if obj.__doc__:
                description = obj.__doc__.strip().split("\n")[0]
            else:
                description = "No description available"
            tasks_info.append((display_name, description))

    # Sort by task name
    tasks_info.sort(key=lambda x: x[0])

    # Create a Rich table
    table = Table(
        title="Available Invoke Tasks",
        box=box.SIMPLE,
        show_header=True,
        header_style="bold cyan",
    )
    table.add_column("Task", style="green", no_wrap=True)
    table.add_column("Description", style="white")

    for name, desc in tasks_info:
        table.add_row(name, desc)

    console.print()
    console.print(table)
    console.print()


@task
def info(context: Context) -> None:
    """Show current Infrahub configuration."""
    edition = "Enterprise" if INFRAHUB_ENTERPRISE else "Community"

    info_msg = (
        f"[cyan]Edition:[/cyan] {edition}\n"
        f"[cyan]Version:[/cyan] {INFRAHUB_VERSION}\n"
        f"[cyan]Project Name:[/cyan] {INFRAHUB_PROJECT_NAME}\n"
        f"[cyan]Compose Source:[/cyan] {COMPOSE_SOURCE}\n"
        f"[cyan]Service Catalog:[/cyan] {'Enabled' if INFRAHUB_SERVICE_CATALOG else 'Disabled'}\n"
        f"[cyan]Local Git Repository:[/cyan] {'Enabled' if INFRAHUB_GIT_LOCAL else 'Disabled'}\n"
        f"[cyan]Command:[/cyan] [dim]{COMPOSE_COMMAND}[/dim]"
    )

    info_panel = Panel(
        info_msg,
        title="[bold]Infrahub Configuration[/bold]",
        border_style="blue",
        box=box.SIMPLE,
    )
    console.print()
    console.print(info_panel)
    console.print()


@task(optional=["rebuild"])
def start(context: Context, rebuild: bool = False) -> None:
    """Start all containers.

    The service catalog runs the published image from registry.opsmill.io. Use --rebuild
    (or set INFRAHUB_SERVICE_CATALOG_BUILD=true) to build it from this checkout instead.
    """
    edition = "Enterprise" if INFRAHUB_ENTERPRISE else "Community"

    # Get infrahub-sdk version
    try:
        import importlib.metadata

        sdk_version = importlib.metadata.version("infrahub-sdk")
    except Exception:
        sdk_version = "unknown"

    local_build = rebuild or INFRAHUB_SERVICE_CATALOG_BUILD

    # Build the compose command with optional service catalog profile
    compose_cmd = get_compose_command(local_build)
    if INFRAHUB_SERVICE_CATALOG:
        compose_cmd = f"{compose_cmd} --profile service-catalog"

    console.print()
    status_msg = (
        f"[green]Starting Infrahub {edition}[/green] [dim]({INFRAHUB_VERSION})[/dim]\n"
        f"[dim]Compose:[/dim] {COMPOSE_SOURCE}\n"
        f"[dim]Infrahub SDK:[/dim] {sdk_version}"
    )
    if INFRAHUB_SERVICE_CATALOG:
        status_msg += "\n[cyan]Service Catalog:[/cyan] Enabled"
    if INFRAHUB_GIT_LOCAL:
        status_msg += "\n[cyan]Local Git Repository:[/cyan] Enabled"
    if local_build:
        status_msg += "\n[yellow]Local image build:[/yellow] Enabled"

    console.print(Panel(status_msg, border_style="green", box=box.SIMPLE))

    if INFRAHUB_SERVICE_CATALOG and not local_build:
        # The image uses a moving tag, so refresh it. An offline run keeps the local copy.
        context.run(f"{compose_cmd} pull --quiet --ignore-pull-failures streamlit-service-catalog")

    build_flag = "--build" if local_build else ""
    context.run(f"{compose_cmd} up -d {build_flag}")

    console.print("[green]✓[/green] Infrahub started successfully")
    if INFRAHUB_SERVICE_CATALOG:
        console.print("[green]✓[/green] Service Catalog available at http://localhost:8501")


@task(optional=["branch"], name="bootstrap")
def bootstrap_py(context: Context, branch: str = "main") -> None:
    """Run the complete bootstrap process."""
    context.run(f"uv run python scripts/bootstrap.py --branch {branch}", pty=True)


@task(name="sandbox-setup")
def sandbox_setup(context: Context) -> None:
    """Build the whole demo on an Infrahub that already runs (the public sandbox entry point).

    The public sandbox pipeline runs this after it deploys an empty Infrahub. It reads only
    environment variables, starts no container and never calls localhost:

    - ``INFRAHUB_ADDRESS`` and ``INFRAHUB_API_TOKEN``: the Infrahub to build the demo on
    - ``INFRAHUB_REPO_URL`` and ``INFRAHUB_REPO_REF``: the repository to register

    It runs the same steps as ``invoke bootstrap`` on main, so running it again gives the same result.
    """
    context.run("uv run python scripts/bootstrap.py --branch main", pty=True)


def _load_virtualization_objects(context: Context, branch: str, deployment: str | None = None) -> None:
    """Load virtualization objects (clusters, physical hosts, VMs) onto the given branch.

    Shared by all demo-dc-* tasks. Standalone and design-independent, but
    each host's own cable_virtualization_host generator only finds leaf
    switches to cable to if they already exist - so this must run *after*
    the DC topology's generator has finished creating them.

    The HTTPS-only security policy/address group must exist *before* any
    VM is loaded, since VM creation immediately triggers
    secure_virtualization_vm, which hard-fails if that data is missing.

    The hypervisor-management segment loads first when one exists for this
    deployment, since it is what gives the hosts a fabric address: a
    ServiceNetworkSegment names exactly one deployment, so there is a file per
    DC design and a design without one leaves its hosts unaddressed.

    Args:
        context: Invoke context
        branch: Branch to load onto
        deployment: Name of the DC deployment, used to find its segment file
    """
    if deployment:
        segment_file = MAIN_DIRECTORY_PATH / "objects" / "segments" / f"hypervisor-mgmt-{deployment}.yml"
        if segment_file.exists():
            console.print(f"\n[cyan]→[/cyan] Loading hypervisor management segment for [bold]{deployment}[/bold]")
            context.run(f"uv run infrahubctl object load {segment_file} --branch {branch}")
        else:
            console.print(
                f"\n[yellow]→[/yellow] No hypervisor segment for [bold]{deployment}[/bold]"
                " - hosts will be cabled but not addressed"
            )
    console.print(f"\n[cyan]→[/cyan] Loading virtualization security policy to branch: [bold]{branch}[/bold]")
    context.run(f"uv run infrahubctl object load objects/security/16_virtualization_vm_security.yml --branch {branch}")

    console.print(f"\n[cyan]→[/cyan] Loading virtualization objects to branch: [bold]{branch}[/bold]")
    context.run(f"uv run infrahubctl object load objects/virtualization/ --branch {branch}")


def _wait_for_generator(description: str, wait_seconds: int) -> None:
    """Display a progress bar while a server-side generator finishes processing."""
    with Progress(
        SpinnerColumn(spinner_name="dots12", style="bold bright_yellow"),
        TextColumn("[progress.description]{task.description}", style="bold white"),
        BarColumn(
            bar_width=40,
            style="yellow",
            complete_style="bright_green",
            finished_style="bold bright_green",
            pulse_style="bright_yellow",
        ),
        TextColumn("[bold bright_cyan]{task.percentage:>3.0f}%"),
        TextColumn("•", style="dim"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        progress_task = progress.add_task(description, total=wait_seconds)
        for _ in range(wait_seconds):
            time.sleep(1)
            progress.update(progress_task, advance=1)


def _run_dc_demo(context: Context, title: str, dc_file: str, branch: str, deployment: str | None = None) -> None:
    """Run the full DC demo pipeline on a fresh branch.

    Owns the ordering so individual demo tasks stay thin: create the branch,
    load the DC topology, wait for the topology generator to build the fabric
    (the virtualization cabling needs the generated leaf switches), load the
    virtualization objects, then open a proposed change.
    """
    console.print()
    console.print(
        Panel(
            f"[bold cyan]{title}[/bold cyan]\n[dim]Branch:[/dim] {branch}",
            border_style="cyan",
            box=box.SIMPLE,
        )
    )

    console.print(f"\n[cyan]→[/cyan] Creating branch: [bold]{branch}[/bold]")
    context.run(f"uv run infrahubctl branch create {branch}")

    console.print("\n[yellow]→[/yellow] Waiting for branch to be ready...")
    time.sleep(10)

    console.print(f"\n[cyan]→[/cyan] Loading [bold]{dc_file}[/bold] to branch: [bold]{branch}[/bold]")
    context.run(f"uv run infrahubctl object load {dc_file} --branch {branch}")

    console.print(f"\n[green]✓[/green] DC topology loaded to branch '[bold green]{branch}[/bold green]'")

    console.print("\n[yellow]→[/yellow] Waiting for generator to complete data creation...")
    _wait_for_generator("⏳ Generator processing", wait_seconds=60)
    console.print("[green]✓[/green] Generator processing complete")

    _load_virtualization_objects(context, branch, deployment=deployment)

    console.print(
        f"\n[bright_magenta]→[/bright_magenta] Creating proposed change for branch '[bold]{branch}[/bold]'..."
    )
    context.run(f"uv run python scripts/create_proposed_change.py --branch {branch}", pty=True)

    console.print()


@task(optional=["branch"], name="demo-dc-arista")
def demo_dc_arista(context: Context, branch: str = "add-dc3") -> None:
    """Create branch and load Arista DC demo topology."""
    _run_dc_demo(
        context,
        title="Arista Data Center Demo",
        dc_file="objects/dc/dc-arista-s.yml",
        branch=branch,
        deployment="dc-arista",
    )


@task(optional=["branch"], name="demo-dc-juniper")
def demo_dc_juniper(context: Context, branch: str = "add-dc5") -> None:
    """Create branch and load Juniper DC demo topology."""
    _run_dc_demo(
        context,
        title="Juniper Data Center Demo",
        dc_file="objects/dc/dc-juniper-s.yml",
        branch=branch,
        deployment="dc-juniper",
    )


@task(optional=["branch"], name="demo-dc-cisco")
def demo_dc_cisco(context: Context, branch: str = "add-dc2") -> None:
    """Create branch and load Cisco DC demo topology."""
    _run_dc_demo(
        context,
        title="Cisco Data Center Demo",
        dc_file="objects/dc/dc-cisco-s.yml",
        branch=branch,
        deployment="dc-cisco",
    )


@task(optional=["branch"], name="demo-vpn-opsmill")
def demo_vpn_opsmill(context: Context, branch: str = "add-vpn-opsmill") -> None:
    """Create branch and load OpsMill VPN segment demo."""
    console.print()
    console.print(
        Panel(
            f"[bold cyan]OpsMill VxLAN VPN Segment Demo[/bold cyan]\n[dim]Branch:[/dim] {branch}",
            border_style="cyan",
            box=box.SIMPLE,
        )
    )

    console.print(f"\n[cyan]→[/cyan] Creating branch: [bold]{branch}[/bold]")
    context.run(f"uv run infrahubctl branch create {branch}")

    console.print(f"\n[cyan]→[/cyan] Loading OpsMill VPN segment to branch: [bold]{branch}[/bold]")
    context.run(f"uv run infrahubctl object load objects/segments/segment-opsmill.yml --branch {branch}")

    console.print(f"\n[green]✓[/green] OpsMill VPN segment loaded to branch '[bold green]{branch}[/bold green]'")

    # Wait for generator to finish creating the data
    console.print("\n[yellow]→[/yellow] Waiting for segment generator to complete...")
    _wait_for_generator("⏳ Segment generator processing", wait_seconds=30)

    console.print("[green]✓[/green] Segment generator processing complete")

    # Create proposed change
    console.print(
        f"\n[bright_magenta]→[/bright_magenta] Creating proposed change for branch '[bold]{branch}[/bold]'..."
    )
    context.run(f"uv run python scripts/create_proposed_change.py --branch {branch}", pty=True)

    console.print()


@task(optional=["branch", "topology"])
def containerlab(context: Context, branch: str = "add-dc3", topology: str = "dc-arista") -> None:
    """Generate configs and deploy containerlab topology."""
    console.print()
    console.print(
        Panel(
            f"[bold magenta]Containerlab Deployment[/bold magenta]\n"
            f"[dim]Branch:[/dim] {branch}\n"
            f"[dim]Topology:[/dim] {topology}",
            border_style="magenta",
            box=box.SIMPLE,
        )
    )

    console.print(f"\n[magenta]→[/magenta] Generating configurations from branch: [bold]{branch}[/bold]")
    context.run(f"uv run scripts/get_configs.py --branch {branch}", pty=True)

    topology_file = f"generated-configs/clab/{topology}.clab.yml"
    console.print(f"\n[magenta]→[/magenta] Deploying containerlab topology: [bold]{topology_file}[/bold]")
    context.run(f"sudo -E containerlab deploy -t {topology_file}")

    console.print(
        f"\n[green]✓[/green] Containerlab topology '[bold green]{topology}[/bold green]' deployed successfully"
    )
    console.print()


@task
def destroy(context: Context) -> None:
    """Destroy all containers."""
    console.print()
    console.print(
        Panel(
            "[red]Destroying all containers and volumes[/red]",
            border_style="red",
            box=box.SIMPLE,
        )
    )
    # Include all profiles to ensure profile-based containers are destroyed
    context.run(f"{COMPOSE_COMMAND} --profile service-catalog down -v")
    console.print("[green]✓[/green] All containers and volumes destroyed")


@task
def stop(context: Context) -> None:
    """Stop all containers."""
    console.print()
    console.print(
        Panel(
            "[yellow]Stopping all containers[/yellow]",
            border_style="yellow",
            box=box.SIMPLE,
        )
    )
    # Include all profiles to ensure profile-based containers are stopped
    context.run(f"{COMPOSE_COMMAND} --profile service-catalog down")
    console.print("[green]✓[/green] All containers stopped")


@task(name="restart-containers")
def restart_containers(context: Context, component: str = "") -> None:
    """Restart Docker containers (without destroying data)."""
    if component:
        console.print()
        console.print(
            Panel(
                f"[yellow]Restarting component:[/yellow] [bold]{component}[/bold]",
                border_style="yellow",
                box=box.SIMPLE,
            )
        )
        context.run(f"{COMPOSE_COMMAND} restart {component}")
        console.print(f"[green]✓[/green] Component '{component}' restarted")
        return

    console.print()
    console.print(
        Panel(
            "[yellow]Restarting all containers[/yellow]",
            border_style="yellow",
            box=box.SIMPLE,
        )
    )
    context.run(f"{COMPOSE_COMMAND} restart")
    console.print("[green]✓[/green] All containers restarted")


@task
def init(context: Context) -> None:
    """Initialize Infrahub: destroy, start, bootstrap, and load demo DC."""
    console.print()
    console.print(
        Panel(
            "[bold magenta]Initialize Infrahub[/bold magenta]\n"
            "[dim]This will destroy all data and rebuild from scratch[/dim]\n\n"
            "[yellow]Steps:[/yellow]\n"
            "  1. Destroy all containers and volumes\n"
            "  2. Start Infrahub\n"
            "  3. Bootstrap (schemas, data, repository)\n"
            "  4. Load Arista DC demo",
            border_style="magenta",
            box=box.SIMPLE,
        )
    )
    console.print()

    # Step 1: Destroy
    console.print("[bold magenta]Step 1/4:[/bold magenta] Destroying containers...")
    destroy(context)
    console.print()

    # Step 2: Start
    console.print("[bold magenta]Step 2/4:[/bold magenta] Starting Infrahub...")
    start(context)
    console.print()

    # Step 3: Bootstrap
    console.print("[bold magenta]Step 3/4:[/bold magenta] Running bootstrap...")
    bootstrap_py(context)
    console.print()

    # Step 4: Demo
    console.print("[bold magenta]Step 4/4:[/bold magenta] Loading Arista DC demo...")
    demo_dc_arista(context)

    console.print()
    console.print(
        Panel(
            "[bold green]✓ Infrahub initialized successfully[/bold green]\n\n"
            "[cyan]Infrahub UI:[/cyan] http://localhost:8000\n"
            + ("[cyan]Service Catalog:[/cyan] http://localhost:8501\n" if INFRAHUB_SERVICE_CATALOG else "")
            + "[cyan]Branch:[/cyan] add-dc3",
            border_style="green",
            box=box.SIMPLE,
        )
    )
    console.print()


@task(name="test-unit")
def test_unit(context: Context) -> None:
    """Run every test that needs no Infrahub deployment."""
    console.print()
    console.print(Panel("[bold cyan]Running Unit Tests[/bold cyan]", border_style="cyan", box=box.SIMPLE))
    # Two invocations because the deployment-free tests live in two places: the unit and smoke
    # directories, and the integration tests marked `offline`, which read repository files only.
    # `bootstrapped_deployment` skips container setup for anything carrying that marker.
    exec_cmds = ["pytest tests/unit tests/smoke", "pytest tests/integration -m offline"]
    for cmd in exec_cmds:
        context.run(cmd)
    console.print("[green]✓[/green] Unit tests completed")


@task(
    name="test-integration",
    help={"tier": "core (default) runs everything but the extended tier; full runs all of it."},
)
def test_integration(context: Context, tier: str = "core") -> None:
    """Run the integration suite against a throwaway Infrahub deployment."""
    if tier not in {"core", "full"}:
        raise Exit(f"tier must be 'core' or 'full', got {tier!r}")
    console.print()
    console.print(Panel("[bold cyan]Running Integration Tests[/bold cyan]", border_style="cyan", box=box.SIMPLE))
    # The extended tier roughly triples the runtime: core runs on every pull request, full on
    # Infrahub-version bump branches and explicit tier=full dispatches of ci.yml.
    marker = "" if tier == "full" else ' -m "not extended"'
    context.run(f"pytest tests/integration{marker}")
    console.print("[green]✓[/green] Integration tests completed")


@task(name="test")
def test_all(context: Context) -> None:
    """Run every test, unit and integration."""
    console.print()
    console.print(Panel("[bold cyan]Running Tests[/bold cyan]", border_style="cyan", box=box.SIMPLE))
    context.run("pytest tests")
    console.print("[green]✓[/green] Tests completed")


@task(name="format")
def format_code(context: Context) -> None:
    """Run ruff to format all Python files."""
    console.print()
    console.print(Panel("[bold green]Formatting Code[/bold green]", border_style="green", box=box.SIMPLE))
    exec_cmds = ["ruff format .", "ruff check . --fix"]
    with context.cd(MAIN_DIRECTORY_PATH):
        for cmd in exec_cmds:
            console.print(f"\n[green]→[/green] Running {cmd}...")
            context.run(cmd)
    console.print("\n[green]✓[/green] Formatting completed!")
    console.print()


@task(name="lint-markdown")
def lint_markdown(context: Context) -> None:
    """Run Linter to check all Markdown files."""
    print(" - Check code with rumdl")
    # No --fail-on: rumdl defaults to `any`, which fails on info, warning and error alike. Passing
    # `error` would keep only error-severity rules enforced and silently stop the rest failing --
    # the same regression the `-s` on yamllint below exists to prevent, in the other direction.
    # ci.yml's markdown gate runs this same invoke task, so that parity is structural rather than two
    # invocations that have to be kept in step by hand.
    exec_cmd = "rumdl check ."
    with context.cd(MAIN_DIRECTORY_PATH):
        context.run(exec_cmd)


@task(name="lint-yaml")
def lint_yaml(context: Context) -> None:
    """Run Linter to check all YAML files."""
    print(" - Check code with yamllint")
    # -s promotes warnings to errors. CI has always passed it and this task never did; without it,
    # routing CI through this task silently ends warning-level YAML enforcement.
    exec_cmd = "yamllint -s ."
    with context.cd(MAIN_DIRECTORY_PATH):
        context.run(exec_cmd)


@task(name="lint-mypy")
def lint_mypy(context: Context) -> None:
    """Run mypy to check all Python files."""
    print(" - Check code with mypy")
    exec_cmd = "mypy --show-error-codes ."
    with context.cd(MAIN_DIRECTORY_PATH):
        context.run(exec_cmd)


@task(name="lint-ruff")
def lint_ruff(context: Context) -> None:
    """Run ruff to lint and check formatting of all Python files."""
    print(" - Check code with ruff")
    # Two commands, not one: `ruff check` does not check formatting, and the `format` task cannot
    # stand in for it because `format` rewrites files and would pass in CI regardless of what it
    # rewrote. `ruff check --select I .` is deliberately absent -- `I` is already in select, and
    # --select sets rather than extends the rule list, so it can never fail on its own.
    exec_cmds = ["ruff check .", "ruff format --check --diff"]
    with context.cd(MAIN_DIRECTORY_PATH):
        for cmd in exec_cmds:
            context.run(cmd)


@task(name="lint")
def lint_all(context: Context) -> None:
    """Run all linters that a laptop can run.

    Every lint job in ci.yml routes through one of the tasks below, with one deliberate exception:
    the ``validate-documentation-style`` job downloads a vale binary and checks ``docs/docs`` with
    it. vale is not a Python dependency and does not come from ``uv.lock``, so it cannot be assumed
    on a contributor's PATH and is not aggregated here. A green ``invoke lint`` is CI's lint set
    minus that prose gate.
    """
    console.print()
    console.print(
        Panel(
            "[bold yellow]Running All Linters[/bold yellow]\n[dim]Markdown → YAML → Ruff → Mypy[/dim]",
            border_style="yellow",
            box=box.SIMPLE,
        )
    )

    console.print("\n[yellow]→[/yellow] Running rumdl...")
    lint_markdown(context)

    console.print("\n[yellow]→[/yellow] Running yamllint...")
    lint_yaml(context)

    console.print("\n[yellow]→[/yellow] Running ruff...")
    lint_ruff(context)

    console.print("\n[yellow]→[/yellow] Running mypy...")
    lint_mypy(context)

    console.print("\n[green]✓[/green] All linters completed!")
    console.print()


@task(optional=["branch"], name="demo-cloud")
def demo_cloud(context: Context, branch: str = "demo-cloud") -> None:
    """Load cloud provider demo data (AWS, GCP, Azure)."""
    console.print()
    console.print(
        Panel(
            f"[bold cyan]Cloud Provider Demo[/bold cyan]\n"
            f"[dim]Branch:[/dim] {branch}\n"
            f"[dim]Providers:[/dim] AWS, GCP, Azure",
            border_style="cyan",
            box=box.SIMPLE,
        )
    )

    console.print(f"\n[cyan]→[/cyan] Creating branch: [bold]{branch}[/bold]")
    context.run(f"uv run infrahubctl branch create {branch}")

    console.print(f"\n[cyan]→[/cyan] Loading cloud schema to branch: [bold]{branch}[/bold]")
    context.run(f"uv run infrahubctl schema load schemas/ --branch {branch}")

    console.print(f"\n[cyan]→[/cyan] Loading cloud objects to branch: [bold]{branch}[/bold]")
    context.run(f"uv run infrahubctl object load objects/cloud/ --branch {branch}")

    console.print(f"\n[green]✓[/green] Cloud demo loaded to branch '[bold green]{branch}[/bold green]'")

    cloud_url = f"http://localhost:8000/objects/CloudResource?branch={branch}"
    console.print()
    console.print(
        Panel(
            f"[bold green]✓ Cloud demo ready[/bold green]\n\n[cyan]Cloud Resources:[/cyan] {cloud_url}",
            border_style="green",
            box=box.SIMPLE,
        )
    )
    console.print()


@task(optional=["branch", "device"], name="demo-conflict")
def demo_conflict(context: Context, branch: str = "conflict-demo", device: str = "cisco-switch-01") -> None:
    """Create a branch with a data conflict for testing conflict resolution."""
    console.print()
    console.print(
        Panel(
            f"[bold bright_red]Conflict Demo[/bold bright_red]\n"
            f"[dim]Branch:[/dim] {branch}\n"
            f"[dim]Device:[/dim] {device}",
            border_style="bright_red",
            box=box.SIMPLE,
        )
    )

    context.run(f"uv run python scripts/create_conflict.py --branch {branch} --device {device}", pty=True)


@task(name="docs")
def docs_build(context: Context) -> None:
    """Build documentation website."""
    console.print()
    console.print(
        Panel(
            f"[bold blue]Building Documentation Website[/bold blue]\n[dim]Directory:[/dim] {DOCUMENTATION_DIRECTORY}",
            border_style="blue",
            box=box.SIMPLE,
        )
    )

    exec_cmd = "pnpm run build"

    with context.cd(DOCUMENTATION_DIRECTORY):
        output = context.run(exec_cmd)

    if output and output.exited != 0:
        console.print("[red]✗[/red] Documentation build failed")
        sys.exit(-1)

    console.print("[green]✓[/green] Documentation built successfully")
    console.print()
