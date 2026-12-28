"""The one way a fixture re-draft gets signed (OMNI-215).

Runs inside AWS as the only step of the ``<name_prefix>-attest-fixture``
Automation document (``run_documents.tf``), with the attester role, never with
the caller's keys. The caller picks a fixture and the run whose box should
draft it. This script has that box run the box-step document's ``redraft``
step and signs the statement it prints.

It signs only for a box the launch document built within the last MAX_AGE_S and
nobody stopped since, and only while that box was told nothing but to say how
its boot goes, asked before the draft and again after it. So nothing the loop
does can have touched the clone, the trace copy or the code that drafted. The
key can be used by the attester role alone: not by the box's role, and not by
the scheduled run's keys.
"""

import base64
import datetime
import json
import re
import time

ASK_EVERY_S = 3
GIVE_UP_S = 330   # the box step's own limit is 300 s
MAX_STATEMENT_BYTES = 4096   # KMS signs no longer message
# A new box boots in about 10 minutes, 40 at most, and is asked at once. SSM
# forgets a command after 30 days, so an old box's history proves nothing.
MAX_AGE_S = 2 * 3600
SLACK_S = 300


def the_box(ec2, name, run_id):
    """(id, launch time) of the one running box of this run, launched by the document."""
    found = ec2.describe_instances(Filters=[
        {"Name": "tag:Name", "Values": [name]},
        {"Name": "tag:sis:created-by", "Values": ["scheduled-run"]},
        {"Name": "tag:sis:run-id", "Values": [run_id]},
        {"Name": "instance-state-name", "Values": ["running"]}])
    boxes = [i for r in found["Reservations"] for i in r["Instances"]]
    if len(boxes) != 1:
        raise RuntimeError(f"refused: {len(boxes)} running boxes of run {run_id}")
    return boxes[0]["InstanceId"], first_boot(boxes[0], datetime.datetime.now(datetime.UTC))


def first_boot(box, now):
    """When *box* was launched, or raise if it is old or was stopped since. Pure.

    LaunchTime is the last start's. The disk is attached once, at the launch.
    """
    disks = [d["Ebs"]["AttachTime"] for d in box.get("BlockDeviceMappings", []) if "Ebs" in d]
    if not disks:
        raise RuntimeError("refused: the box shows no disk, so its age is unknown")
    launched, slack = min(disks), datetime.timedelta(seconds=SLACK_S)
    if box["LaunchTime"] - launched > slack:
        raise RuntimeError("refused: this box was stopped and started since its launch")
    if now - launched > datetime.timedelta(seconds=MAX_AGE_S):
        raise RuntimeError(f"refused: this box is older than {MAX_AGE_S // 3600} hours")
    return launched


def pages(ask, key, **asked):
    """Every entry of a paged SSM list."""
    while True:
        page = ask(**asked)
        yield from page.get(key, [])
        if not page.get("NextToken"):
            return
        asked["NextToken"] = page["NextToken"]


def refuse_unless_only_booted(ssm, instance, launched, step_document, drafting=None):
    """Raise if this box was told anything but its boot step and the command *drafting*.

    Two lists, because each misses some: a command sent by tag names no instance
    in the first, and one not delivered yet has no invocation in the second. A
    command by tag may be meant for this box, so it counts as if it were.
    """
    since = (launched - datetime.timedelta(seconds=SLACK_S)).strftime("%Y-%m-%dT%H:%M:%SZ")
    allowed = {drafting} - {None}
    for command in pages(ssm.list_commands, "Commands", MaxResults=50,
                         Filters=[{"key": "InvokedAfter", "value": since}]):
        named = command.get("InstanceIds") or []
        if command["CommandId"] == drafting or (
                named and instance not in named and not command.get("Targets")):
            continue
        if command.get("DocumentName") != step_document \
                or (command.get("Parameters") or {}).get("Step") != ["boot"]:
            raise RuntimeError("refused: this box was already told more than to boot")
        allowed.add(command["CommandId"])
    for ran in pages(ssm.list_command_invocations, "CommandInvocations",
                     InstanceId=instance, MaxResults=50):
        if ran["CommandId"] not in allowed:
            raise RuntimeError("refused: this box already ran more than its boot step")


def have_it_drafted(ssm, instance, step_document, fixture, run_id):
    """(the command's id, status, stdout, stderr) of the redraft step, drafted or not."""
    sent = ssm.send_command(
        InstanceIds=[instance], DocumentName=step_document, DocumentVersion="$DEFAULT",
        Parameters={"Step": ["redraft"], "RunId": [run_id], "Options": [f"--fixture={fixture}"]},
        TimeoutSeconds=60, Comment="OMNI-215 fixture re-draft")["Command"]["CommandId"]
    waited = 0
    while waited < GIVE_UP_S:
        time.sleep(ASK_EVERY_S)
        waited += ASK_EVERY_S
        try:
            now = ssm.get_command_invocation(CommandId=sent, InstanceId=instance)
        except ssm.exceptions.InvocationDoesNotExist:
            continue
        if now["Status"] not in ("Pending", "InProgress", "Delayed"):
            return (sent, now["Status"], now.get("StandardOutputContent", ""),
                    now.get("StandardErrorContent", ""))
    raise RuntimeError("the redraft step did not finish")


def outcome(status, output, errors=""):
    """(what the box said, the statement line to sign or ""). Pure."""
    said = re.findall(r"^SIS_REDRAFT (.*)$", output, re.M)
    statements = re.findall(r"^SIS_STATEMENT (.*)$", output, re.M)
    if status != "Success" or not said:
        why = " ".join(errors.split())[-600:]
        return (said[-1] if said else
                f"refused the redraft step ended {status}{': ' if why else ''}{why}"), ""
    if not said[-1].startswith("drafted "):
        return said[-1], ""
    if len(statements) != 1:
        return f"refused the box printed {len(statements)} statements", ""
    return said[-1], statements[0]


def refuse_another_job(statement, fixture, run_id):
    """Raise unless *statement* is about this job. Pure.

    What it says of the draft is checked at promotion, against specs/.
    """
    body = json.loads(statement)
    if body.get("kind") != "fixture-redraft" or body.get("fixture") != fixture \
            or body.get("run_id") != run_id:
        raise RuntimeError("refused: the box's statement is about another job")
    if len(statement.encode("utf-8")) > MAX_STATEMENT_BYTES:
        raise RuntimeError("refused: the box's statement is too long to sign")


def attest(events, context):
    """The document's handler: the box's answer, and the attestation if it drafted."""
    import boto3

    ec2, ssm, kms = boto3.client("ec2"), boto3.client("ssm"), boto3.client("kms")
    fixture, run_id, document = events["Fixture"], events["RunId"], events["StepDocument"]
    # The document's own patterns take a line break after the last character.
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,63}", fixture) \
            or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", run_id):
        raise RuntimeError("refused: not a fixture's name, or not a run's id")
    instance, launched = the_box(ec2, events["Name"], run_id)
    refuse_unless_only_booted(ssm, instance, launched, document)
    drafting, *answer = have_it_drafted(ssm, instance, document, fixture, run_id)
    said, statement = outcome(*answer)
    if not statement:
        return {"Outcome": said[:1500], "Attestation": "none"}
    refuse_another_job(statement, fixture, run_id)
    # A start sent while it drafted could have changed the draft under it.
    refuse_unless_only_booted(ssm, instance, launched, document, drafting)
    signed = kms.sign(KeyId=events["KeyId"], Message=statement.encode("utf-8"),
                      MessageType="RAW", SigningAlgorithm="ECDSA_SHA_256")["Signature"]
    return {"Outcome": said, "Attestation": json.dumps(
        {"schema": 1, "statement": statement,
         "signature": base64.b64encode(signed).decode("ascii")}, sort_keys=True)}
