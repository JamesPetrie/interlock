# Sourced by the job scripts, start.sh and stop.sh, after they set IL_STACK (the stack's source tree, default
# ~/ilstack/stack): where the rest is. IL_ENV the virtualenv, IL_RUN the run directory (job output, logs),
# IL_KEYS the key directory. All four are exported, so that jobs submitted from here find the same; the stack
# in IL_STACK goes first on PYTHONPATH, ahead of whatever tree the virtualenv's editable install points at.
IL_ENV="${IL_ENV:-$HOME/ilstack/env}"
IL_RUN="${IL_RUN:-$HOME/ilstack/run}"
IL_KEYS="${IL_KEYS:-$HOME/ilstack/keys}"
export IL_STACK IL_ENV IL_RUN IL_KEYS
case ":${PYTHONPATH:-}:" in
  *":$IL_STACK:"*) ;;
  *) export PYTHONPATH="$IL_STACK${PYTHONPATH:+:$PYTHONPATH}" ;;
esac
. "$IL_ENV/bin/activate"
