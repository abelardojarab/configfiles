"""Read-only MCP server for the Slurm cluster.

Runs the Slurm client commands (sinfo, squeue, scontrol show, sacct)
and returns their output; nothing here submits, cancels or changes a
job or node. The container has host networking to reach slurmctld and
slurmdbd, the host's munge socket to authenticate, the host's user
and group files to name job owners, and the cluster's slurm.conf; it
listens only on the Docker bridge address (see docker-compose.yml),
where stack containers and Hermes reach it.

Arguments are checked against narrow patterns and passed as argv, never
through a shell.
"""

import datetime
import os
import re
import subprocess

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
# A ToolError's message reaches the caller; any other exception shows
# only "Error executing tool <name>".
from mcp.server.mcpserver.exceptions import (  # pylint: disable=import-error
    ToolError)

_TIMEOUT = 30
_MAX_OUTPUT = 60_000
_JOB_ID = re.compile(r"\d{1,10}(_\d{1,6})?")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# Before any job: where a lookup by job id starts.
_EPOCH = datetime.date(2000, 1, 1)
_STATES = {"pending", "configuring", "running", "suspended", "completing",
           "completed",
           "failed", "cancelled", "timeout", "node_fail", "preempted",
           "out_of_memory"}

mcp = MCPServer(
    "slurm",
    instructions=(
        "Read-only view of the Slurm cluster: nodes, the job queue, job "
        "details and accounting history. It cannot submit, cancel or "
        "change anything. GPUs show only where slurm.conf declares them "
        "as gres; (null) means not reported, not that a node has none."),
)


def _slurm(*args):
    """Run a Slurm client command; return its output, or the error.

    Raises ToolError with the command's message when it fails, so the
    tool call reports it.
    """
    try:
        done = subprocess.run(list(args), capture_output=True, text=True,
                              timeout=_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise ToolError(f"{args[0]} took over {_TIMEOUT}s") from None
    # Some errors (squeue -u for an unknown user) exit 0 with only a
    # header on stdout; the message on stderr is what matters.
    if done.returncode != 0 or "error" in done.stderr.lower():
        raise ToolError(f"{args[0]} failed: {done.stderr.strip()[:2000]}")
    out = done.stdout.strip() or "(no output)"
    if len(out) > _MAX_OUTPUT:
        out = out[:_MAX_OUTPUT] + "\n... (cut; narrow the query)"
    return out


def _check(value, pattern, what):
    """Return value if it fully matches pattern, else raise ToolError."""
    if not pattern.fullmatch(value):
        raise ToolError(f"not a valid {what}: {value!r}")
    return value


# Every tool only reads; clients such as Codex run read-only tools
# without asking.
_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False)


@mcp.tool(annotations=_READ_ONLY)
def cluster_status() -> str:
    """One line per node and partition (a node in several partitions
    repeats; count its CPUs once): state, CPUs (allocated/idle/other/total),
    memory in MB, free memory, gres (GPUs, only where slurm.conf
    declares them; (null) means not reported) and the reason if down."""
    return _slurm("sinfo", "-N", "-o",
                  "%N|%P|%T|%C|%m|%e|%G|%E")


@mcp.tool(annotations=_READ_ONLY)
def partitions() -> str:
    """Partitions with their time limit, node counts by state and nodes."""
    return _slurm("sinfo", "-s")


@mcp.tool(annotations=_READ_ONLY)
def node_details(node: str) -> str:
    """Everything slurmctld knows about one node (scontrol show node):
    its CPUs, load, memory, gres, state and the reason if it is down."""
    return _slurm("scontrol", "show", "node", _check(node, _NAME, "node"))


@mcp.tool(annotations=_READ_ONLY)
def job_queue(user: str = "", state: str = "") -> str:
    """Jobs in the queue: id, partition, name, user, state, run time,
    time limit, nodes and reason. user and state narrow the list; state
    is one of the job states listed in the error for a wrong one."""
    args = ["squeue", "-o", "%i|%P|%j|%u|%T|%M|%l|%D|%R"]
    if user:
        args += ["-u", _check(user, _NAME, "user")]
    if state:
        if state.lower() not in _STATES:
            raise ToolError(f"state must be one of {sorted(_STATES)}")
        args += ["-t", state.upper()]
    return _slurm(*args)


@mcp.tool(annotations=_READ_ONLY)
def job_details(job_id: str) -> str:
    """Everything slurmctld knows about a queued or recent job
    (scontrol show job). For older jobs use job_history."""
    return _slurm("scontrol", "show", "job",
                  _check(job_id, _JOB_ID, "job id"))


@mcp.tool(annotations=_READ_ONLY)
def job_history(days: int | None = None, user: str = "",
                job_id: str = "") -> str:
    """Finished and running jobs from accounting (sacct), one line per
    job: id, name, user, partition, state, exit code, elapsed, start,
    end, nodes and allocated resources. days is how far back, 1 to 31;
    by default 1, or all of history when job_id is given."""
    if days is not None and not 1 <= days <= 31:
        raise ToolError("days must be between 1 and 31")
    # Slurm 19.05 has no now-N syntax; give the start date instead.
    if days is not None or not job_id:
        start = datetime.date.today() - datetime.timedelta(days=days or 1)
    else:
        start = _EPOCH
    args = ["sacct", "-X", "--parsable2", "-S", start.isoformat(),
            "-o", "JobID,JobName,User,Partition,State,ExitCode,Elapsed,"
                  "Start,End,NodeList,AllocTRES"]
    if user:
        args += ["-u", _check(user, _NAME, "user")]
    else:
        args += ["-a"]
    if job_id:
        args += ["-j", _check(job_id, _JOB_ID, "job id")]
    return _slurm(*args)


if __name__ == "__main__":
    mcp.run("streamable-http", host=os.environ.get("BIND", "127.0.0.1"),
            port=int(os.environ.get("PORT", "8000")))
