#!/bin/bash
# 编译论文。同一个稿件目录同一时间只跑一个 latexmk：多个写作 agent 和看板上的「编译」按钮共用一把锁，
# 后来的会排队等待，避免两个 latexmk 同时改写 .aux/.bbl 把编译搞乱。
# 用法: paper_compile.sh [稿件目录] [主文件.tex]
# 不给主文件时，选目录下带 \documentclass、编译过的 .tex（有多个时取 PDF 最新的那个）；
# 都没编译过时，目录里只有一个主文件就用它。
# 引擎沿用上次编译记录（<主文件>.fdb_latexmk）里的 pdflatex / xelatex / lualatex。
set -u
dir=$(cd "${1:-.}" 2>/dev/null && pwd -P) || { echo "目录不存在: ${1:-.}" >&2; exit 2; }
cd "$dir" || exit 2
main="${2:-}"
if [ -z "$main" ]; then
    newest=-1
    unbuilt=()
    for f in *.tex; do
        [ -f "$f" ] && grep -qE '^[[:space:]]*\\documentclass' "$f" || continue
        grep -qE '^[[:space:]]*\\documentclass(\[[^]]*\])?\{standalone\}' "$f" && continue
        base="${f%.tex}"
        if [ -e "$base.pdf" ] || [ -e "$base.fdb_latexmk" ]; then
            t=$(stat -c %Y "$base.pdf" 2>/dev/null || echo 0)
            if [ "$t" -gt "$newest" ]; then newest=$t; main=$f; fi
        else
            unbuilt+=("$f")
        fi
    done
    # Never built before: fine as long as there is exactly one document here.
    [ -z "$main" ] && [ "${#unbuilt[@]}" -eq 1 ] && main=${unbuilt[0]}
fi
[ -n "$main" ] && [ -f "$main" ] || { echo "在 $dir 找不到要编译的主 .tex 文件，请把文件名作为第二个参数传入" >&2; exit 2; }

engine=$(grep -oE '^\["(pdflatex|xelatex|lualatex)"\]' "${main%.tex}.fdb_latexmk" 2>/dev/null | head -n 1 | tr -d '["]')
case "${engine:-pdflatex}" in
    xelatex) flag=-xelatex ;;
    lualatex) flag=-lualatex ;;
    *) flag=-pdf; engine=pdflatex ;;
esac

lock="${XDG_RUNTIME_DIR:-/tmp}/paper-compile-$(printf %s "$dir" | md5sum | cut -c1-16).lock"
exec 9>"$lock"
if ! flock -n 9; then
    echo "另一个编译正在进行，排队等待…"
    flock -w 300 9 || { echo "等待其它编译超过 5 分钟，放弃" >&2; exit 75; }
fi
echo "编译 $main（$engine）"
exec latexmk "$flag" -interaction=nonstopmode -halt-on-error -file-line-error "$main"
