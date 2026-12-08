# Sourced by the job scripts, start.sh, stop.sh and exchange.sh, after they set IL_STACK (the stack's source tree,
# default ~/ilstack/stack): the site's settings and the layout (site.sh: IL_SITE names the site; IL_ENV the
# virtualenv, IL_RUN the run directory, IL_KEYS the key directory, ...). All are exported, IL_STACK too, so that
# jobs submitted from here find the same; the stack in IL_STACK goes first on PYTHONPATH, ahead of whatever tree
# the virtualenv's editable install points at. Returns 1 when site.sh does.
. "$IL_STACK/deploy/site.sh" || return 1
export IL_STACK
case ":${PYTHONPATH:-}:" in
  *":$IL_STACK:"*) ;;
  *) export PYTHONPATH="$IL_STACK${PYTHONPATH:+:$PYTHONPATH}" ;;
esac
. "$IL_ENV/bin/activate"
