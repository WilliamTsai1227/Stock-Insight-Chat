---
name: sync-branches
description: 檢查 GitHub 遠端所有分支與進度，同步到本機（建立缺少的分支、fast-forward 落後的分支），遇到分歧或衝突時停下來列出細節並問使用者怎麼處理
argument-hint: [選填：只同步特定分支，例如 main feat/mobile-ui；不帶則全部]
disable-model-invocation: true
---

把 GitHub 遠端（`origin`）所有分支的最新進度同步到本機這個專案。

使用者補充說明：$ARGUMENTS（有列分支名稱就只處理那些分支）

## 原則
- **只做安全的動作**：建立追蹤分支、fast-forward。任何會改寫歷史、丟掉本機 commit 或需要合併的動作，一律先問使用者。
- 不 `push`、不 `--force`、不刪除本機分支、不自動 `stash`（除非使用者選了要這樣做）。
- 不切換使用者目前所在的分支；更新其他分支用 `git fetch origin <b>:<b>`，不用 checkout。

## 步驟

1. **前置檢查**
   - `git rev-parse --show-toplevel`、`git branch --show-current`、`git status --porcelain`（記下工作目錄是否有未 commit 的改動）。
   - 如果正在 merge／rebase／cherry-pick（`.git/MERGE_HEAD`、`.git/rebase-merge`、`.git/rebase-apply` 存在）→ 停下來告訴使用者，先處理完再同步。

2. **抓遠端**：`git fetch origin --prune --tags`。失敗（網路、權限）→ 回報錯誤訊息並結束。

3. **盤點**：
   ```bash
   git for-each-ref --format='%(refname:short)|%(upstream:short)|%(upstream:track)' refs/heads
   git for-each-ref --format='%(refname:lstrip=3)' refs/remotes/origin | grep -v '^HEAD$'
   git worktree list --porcelain   # 找出被其他 worktree checkout 的分支
   ```
   把每個分支歸類：

   | 狀態 | 判斷方式 | 動作 |
   |---|---|---|
   | 遠端有、本機沒有 | 遠端清單有、`refs/heads` 沒有 | `git branch --track <b> origin/<b>` |
   | 已同步 | track 為空 | 不動 |
   | 只落後 | `[behind N]` | fast-forward（見步驟 4） |
   | 只領先 | `[ahead N]` | 不動，回報「有 N 個 commit 尚未 push」 |
   | 分歧 | `[ahead N, behind M]` | 不動，進步驟 5 |
   | 遠端已刪除 | `[gone]` | 不動，回報（可能 PR 已 merge），問使用者要不要刪本機分支 |
   | 本機分支沒設 upstream，但遠端有同名分支 | upstream 為空 | 用 `git rev-list --left-right --count <b>...origin/<b>` 判斷，照上面的規則處理，並建議 `git branch -u origin/<b> <b>` |

4. **fast-forward 落後的分支**
   - **非目前分支**：`git fetch origin <b>:<b>`（git 只接受 fast-forward，不會改壞東西）。
     如果該分支被其他 worktree checkout，git 會拒絕 → 改到那個 worktree 跑 `git -C <worktree路徑> merge --ff-only origin/<b>`（該 worktree 有未 commit 改動就跳過並回報）。
   - **目前分支**：
     - 工作目錄乾淨 → `git merge --ff-only origin/<b>`。
     - 有未 commit 改動 → 先看改動的檔案跟遠端新 commit 動到的檔案（`git diff --name-only HEAD origin/<b>`）有沒有重疊：
       - 沒重疊 → `git merge --ff-only origin/<b>` 通常會成功（git 會保留未 commit 的改動）；失敗就停下來回報。
       - 有重疊 → 不動，列出重疊檔案，問使用者：先 commit、`git stash` 後再同步再 `stash pop`，或先略過這個分支。

5. **分歧的分支：先預測衝突，再問使用者**
   - 列出雙方各自的 commit：
     ```bash
     git log --oneline origin/<b>..<b>   # 只在本機的
     git log --oneline <b>..origin/<b>   # 只在遠端的
     ```
   - 不碰工作目錄，預測合併會不會衝突：
     ```bash
     git merge-tree --write-tree --name-only --no-messages <b> origin/<b>
     ```
     exit code 0 = 可乾淨合併；1 = 有衝突，輸出第一行之後是衝突檔案清單。
   - 用 AskUserQuestion 問使用者（每個分歧分支一題，題目內寫清楚分支名、雙方 commit 數、會不會衝突、衝突檔案）。選項：
     1. **Rebase 到遠端**（`git rebase origin/<b>`）— 保持歷史線性；本機 commit 已經 push 過時不建議。
     2. **Merge 遠端**（`git merge origin/<b>`）— 產生 merge commit，不改寫既有 commit。
     3. **改用遠端版本**（`git reset --hard origin/<b>`）— **會丟掉本機那 N 個 commit**，執行前先 `git branch backup/<b>-<日期> <b>` 備份，並在題目中明說。
     4. **先不處理** — 保持原狀，只回報。
   - 使用者選 rebase／merge 且分支不是目前分支 → 用 `git worktree add <scratchpad 路徑>/sync-<b> <b>` 在暫時 worktree 處理，完成後 `git worktree remove`，不要切換使用者的分支。是目前分支且工作目錄不乾淨 → 先照步驟 4 的方式問要不要 stash。

6. **真的發生衝突時**
   - 不要自己決定怎麼合。列出 `git diff --name-only --diff-filter=U` 的檔案，每個檔案摘要雙方改了什麼（讀衝突標記 `<<<<<<<`／`=======`／`>>>>>>>` 的區塊，說明「本機版」和「遠端版」各自的意圖）。
   - 用 AskUserQuestion 問：
     1. **我來協助逐檔解決** — 提出合併後的內容讓使用者確認，確認後 `git add`，再 `git rebase --continue` 或 `git commit`。
     2. **全部採用遠端版本**／**全部採用本機版本**（`git checkout --theirs/--ours`；rebase 時 ours/theirs 意思相反，要說清楚）。
     3. **放棄這次合併**（`git merge --abort` 或 `git rebase --abort`），回到原狀。
     4. **保留衝突狀態，使用者自己在編輯器處理** — 告訴使用者完成後要跑的指令。
   - 解決完跑 `python3 -m pytest -q` 確認沒壞；失敗就回報，不要自行再改程式。

7. **最後回報**（用表格）：
   - 每個分支：同步前狀態 → 做了什麼 → 同步後狀態（`git for-each-ref --format='%(refname:short) %(upstream:track)' refs/heads` 再跑一次對照）。
   - 新建立的本機分支。
   - 尚未 push 的本機 commit（只領先的分支）。
   - 遠端已刪除的分支（`[gone]`）。
   - 仍待使用者決定的分歧／衝突，以及建立的備份分支名稱。
   - 目前所在分支，確認沒被切換。
