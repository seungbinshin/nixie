import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { request } from "../api";
import type { DeletionReceipt } from "../types";
import "./DeletionButton.css";

interface Props {
  api: string;
  kind: DeletionReceipt["target_type"];
  id: string;
  preview: string;
  disabled?: boolean;
  onPending?(id: string | null): void;
  onDeleted(receipt: DeletionReceipt): void;
}

export function deletionNotice({ affected }: Pick<DeletionReceipt, "affected">) {
  const counts = [];
  if (affected.memory.length) counts.push(`메모리 ${affected.memory.length}건`);
  if (affected.archive.length) counts.push(`문서 ${affected.archive.length}건`);
  return `${counts.join("과 ")}을 조회와 검색에서 제외했습니다.`;
}

/** Render outside the memory editor form. Only the explicit confirm button can send a request. */
export function DeletionButton({ api, kind, id, preview, disabled, onPending, onDeleted }: Props) {
  const title = kind === "memory" ? "메모리 삭제 요청" : "문서 삭제 요청";
  const label = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(false);

  useEffect(() => {
    if (open && !dialog.current?.open) dialog.current?.showModal();
  }, [open]);

  function cancel() {
    if (saving) return;
    dialog.current?.close?.();
    setOpen(false);
  }

  async function confirm() {
    if (saving) return;
    setSaving(true);
    onPending?.(id);
    setError(false);
    let receipt: DeletionReceipt;
    try {
      receipt = await request<DeletionReceipt>(api + "/deletions", {
        method: "POST", body: { target_type: kind, target_id: id, confirmed: true },
      });
    } catch {
      setSaving(false);
      setError(true);
      return;
    } finally {
      onPending?.(null);
    }
    dialog.current?.close?.();
    setOpen(false);
    setSaving(false);
    onDeleted(receipt);
  }

  return <>
    <button type="button" className="btn btn--small delete-request" aria-haspopup="dialog" disabled={disabled}
            onClick={() => { setError(false); setOpen(true); }}>{title}</button>
    {open && createPortal(
      <dialog className="settings deletion" aria-labelledby={label} aria-describedby={label + "-scope"} ref={dialog}
              onCancel={(e) => { e.preventDefault(); cancel(); }}>
        <h2 id={label}>{title}</h2>
        <p className="delete-preview" dir="auto">{preview}</p>
        <p id={label + "-scope"}>{kind === "memory"
          ? "이 메모리를 에이전트 답변과 검색에서 제외합니다. 연결된 저장 문서와 요약도 함께 제외됩니다."
          : "이 문서와 연결된 후속 메모, 파생 요약, 승격 메모리를 조회와 검색, 에이전트 답변에서 제외합니다."}</p>
        <p>원본과 감사 기록은 보존됩니다. 삭제 요청은 되돌릴 수 없습니다.</p>
        <p className="small muted">동기화한 폴더에서는 변경되지 않은 사본만 정리합니다. 직접 수정한 사본과 이미 내려받은 ZIP은 별도로 정리해 주세요.</p>
        {error && <p className="error" role="alert">삭제 요청 결과를 확인하지 못했습니다. 다시 시도해 주세요.</p>}
        <div className="dialog-actions">
          <button type="button" className="btn" disabled={saving} onClick={cancel}>취소</button>
          <button type="button" className="btn delete-confirm" disabled={saving} aria-busy={saving}
                  onClick={() => void confirm()}>{saving ? "요청 중…" : "삭제 확인"}</button>
        </div>
      </dialog>, document.body)}
  </>;
}
