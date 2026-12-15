#!/bin/bash
# The texts the engine load tool's requests are cut from (requests.py): five books of Project Gutenberg as plain text,
# fetched into DIR (made when not there) and checked against their sha256 of 2026-12-15, the day of the first list. A
# book that Gutenberg has changed since stops it with one line: a list made from it would differ from that day's. The
# books are not in the repository. Run it where the web is reachable (the cluster's login node will do: five files,
# 5.7 MB):
#
#     deploy/engine-load/books.sh DIR
#
# A book already in DIR with its sha256 is not fetched again.
if [ $# -ne 1 ]; then echo "usage: books.sh DIR" >&2; exit 1; fi
DIR=$1
mkdir -p "$DIR" || exit 1
while read -r N SUM TITLE; do
  F=$DIR/pg$N.txt
  if [ -f "$F" ] && [ "$(sha256sum < "$F" | cut -d' ' -f1)" = "$SUM" ]; then
    echo "ok   pg$N.txt ($TITLE), there already"
    continue
  fi
  if ! curl -sSfL --retry 3 -m 300 -A ilstack-books -o "$F.part" "https://www.gutenberg.org/cache/epub/$N/pg$N.txt"; then
    rm -f "$F.part"
    echo "books.sh: pg$N.txt ($TITLE) could not be fetched" >&2; exit 1
  fi
  GOT=$(sha256sum < "$F.part" | cut -d' ' -f1)
  if [ "$GOT" != "$SUM" ]; then
    rm -f "$F.part"
    echo "books.sh: pg$N.txt ($TITLE) is not the text of 2026-12-15: sha256 $GOT" >&2; exit 1
  fi
  mv "$F.part" "$F"
  echo "ok   pg$N.txt ($TITLE)"
done << 'EOF'
1342 3f6bb9d6f78e0293b56acd4714dd68cb7d6d1d293402031ce9d5a216bcaf9d75 Pride and Prejudice
1661 922e2a12ccb43a4c9544c260b2166c6ad2097aeb5957faeee113f173bb857cd0 The Adventures of Sherlock Holmes
2701 b5e88b71a1cda068e9ab1d94344c9d932338ba6da1a66def97a1aecd9cfcc87d Moby Dick
3300 e91d52dca43fd0fd69baf7776b00a5d8e74b69675b6b608ca8a0378aaf3ae58d The Wealth of Nations
98 d54c2b80d40a40b982cd88852c6180bb944d95acdb028af3d0e01a1750681784 A Tale of Two Cities
EOF
