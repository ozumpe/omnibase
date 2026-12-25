"""The one way the scheduled run's keys can get a box (OMNI-249).

Runs inside AWS as the only step of the ``<name_prefix>-launch-box`` Automation
document (``run_documents.tf``), with the launcher role, never with the
caller's keys. The caller picks a release tag and a run id; everything else,
user_data above all, comes from the document. That is the point: IAM can't put
a condition on user_data, so whoever may call ``ec2:RunInstances`` with the
box's role can boot a machine that hands them the run's secret.

At most one box: IAM has no condition for the count either, so it is checked
here, before the launch and again after it. Two launches at once both see two
boxes and both take theirs down.
"""

import re
import time

UBUNTU_AMI = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
REF_PLACEHOLDER = "@REPO_REF@"
SETTLE_S = 15  # describe_instances lags a launch by a few seconds


def live_boxes(ec2, name):
    """Ids of the instances with the box's Name tag that are not terminated."""
    found = ec2.describe_instances(Filters=[
        {"Name": "tag:Name", "Values": [name]},
        {"Name": "instance-state-name",
         "Values": ["pending", "running", "stopping", "stopped"]}])
    return sorted(i["InstanceId"] for r in found["Reservations"] for i in r["Instances"])


def release(ref):
    """(major, minor, patch) of a release tag, or None if it isn't one. Pure."""
    found = re.fullmatch(r"v([0-9]+)\.([0-9]+)\.([0-9]+)", ref)
    return tuple(int(n) for n in found.groups()) if found else None


def request(events, ami, root_device):
    """The arguments of the one RunInstances call. Pure."""
    ref, run_id = events["RepoRef"], events["RunId"]
    if release(ref) is None:
        raise ValueError("RepoRef is not a release tag")
    # The box runs the tag's own bootstrap as root, so an old release brings
    # back whatever has been fixed since. No oldest tag to compare: refuse.
    oldest = release(events["MinRef"])
    if oldest is None or release(ref) < oldest:
        raise ValueError(f"RepoRef {ref} is older than {events['MinRef']}, the release the "
                         "base stack was applied from")
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", run_id):
        raise ValueError("RunId is not YYYYMMDDTHHMMSSZ")
    if REF_PLACEHOLDER not in events["UserData"]:
        raise ValueError("the user data has no place for RepoRef")
    return {
        "ClientToken": events["ExecutionId"],  # a retried call launches no second box
        "ImageId": ami,
        "InstanceType": events["InstanceType"],
        "MinCount": 1,
        "MaxCount": 1,
        "SecurityGroupIds": [events["SecurityGroupId"]],
        "IamInstanceProfile": {"Name": events["InstanceProfile"]},
        "MetadataOptions": {"HttpEndpoint": "enabled", "HttpTokens": "required"},
        "BlockDeviceMappings": [{"DeviceName": root_device, "Ebs": {
            "VolumeSize": int(events["VolumeGb"]), "VolumeType": "gp3",
            "Encrypted": True, "DeleteOnTermination": True}}],
        "UserData": events["UserData"].replace(REF_PLACEHOLDER, ref),
        "TagSpecifications": [{"ResourceType": "instance", "Tags": [
            {"Key": "Name", "Value": events["Name"]},
            {"Key": "sis:created-by", "Value": "scheduled-run"},
            {"Key": "sis:run-id", "Value": run_id}]}],
    }


def launch(events, context):
    """The document's handler: launch the box, or raise and leave none behind."""
    import boto3

    ec2, ssm = boto3.client("ec2"), boto3.client("ssm")
    there = live_boxes(ec2, events["Name"])
    if there:
        raise RuntimeError(f"refused: a box already exists: {', '.join(there)}")
    ami = ssm.get_parameter(Name=UBUNTU_AMI)["Parameter"]["Value"]
    root_device = ec2.describe_images(ImageIds=[ami])["Images"][0]["RootDeviceName"]
    made = ec2.run_instances(**request(events, ami, root_device))["Instances"][0]["InstanceId"]
    try:
        time.sleep(SETTLE_S)
        others = [i for i in live_boxes(ec2, events["Name"]) if i != made]
        if others:
            raise RuntimeError(f"refused: launched beside {', '.join(others)}")
    except Exception:
        ec2.terminate_instances(InstanceIds=[made])
        raise
    return {"InstanceId": made}
