# The only thing the scheduled run's keys can run on the box (OMNI-249): the
# <name_prefix>-box-step Command document (run_documents.tf), as root. SSM fills
# in Step, RunId and Options only after checking each against the document's own
# pattern, none of which admits a quote, a $ or any other shell character.
#
# What a step does is the box's own copy of scripts/aws_scheduled_run.py, from
# the release tag it cloned, so changing a step needs a release, not a new
# document. Only `boot` is here: it must answer before the clone is there.
set -eu
step='{{ Step }}'
driver=/home/ubuntu/omnibase/scripts/aws_scheduled_run.py
if [ "$step" = boot ]; then
  st=$(cloud-init status 2>/dev/null | sed -n 's/^status: //p')
  if grep -q '^sis bootstrap complete' /var/log/sis-bootstrap.log 2>/dev/null; then
    echo SIS_BOOT done
  elif [ "$st" = error ] || [ "$st" = done ] || [ "$st" = degraded ]; then
    echo SIS_BOOT failed
    tail -n 20 /var/log/sis-bootstrap.log 2>/dev/null || true  # no log yet is still an answer
  else
    echo SIS_BOOT running
  fi
  exit 0
fi
if [ ! -f "$driver" ]; then
  echo "SIS_REFUSED: no clone on this box yet"
  exit 3
fi
if ! grep -q '^BOX_STEPS = ' "$driver"; then
  echo "SIS_REFUSED: the release on this box is older than the box-step document (OMNI-249)"
  exit 3
fi
# --run-id comes last, so nothing in Options can stand in for it.
if [ "$step" = start ] || [ "$step" = redraft ]; then
  exec python3 -I "$driver" box "$step" {{ Options }} --run-id '{{ RunId }}'
fi
exec python3 -I "$driver" box "$step" --run-id '{{ RunId }}'
