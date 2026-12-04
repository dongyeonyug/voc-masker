export default function UploadPage({
  files,
  setFiles,
  addFiles,
  dragging,
  setDragging,
  inputRef,
  onNext,
  busy,
}) {
  return (
    <section className="upload-panel" aria-label="엑셀 파일 업로드">
      <div
        className={'drop' + (dragging ? ' over' : '')}
        onDragOver={(e) => {
          e.preventDefault()
          setDragging(true)
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          e.preventDefault()
          setDragging(false)
          addFiles(e.dataTransfer.files)
        }}
      >
        <h2>엑셀 파일을 끌어다 놓으세요</h2>
        <button
          className="primary"
          disabled={busy}
          onClick={() => inputRef.current?.click()}
        >
          파일 선택
        </button>
        <input
          ref={inputRef}
          type="file"
          multiple
          accept=".xlsx,.xlsm"
          hidden
          onChange={(e) => {
            addFiles(e.target.files)
            e.target.value = ''
          }}
        />
      </div>
      {files.map((f) => (
        <div className="upload-file" key={f.name}>
          <strong>{f.name}</strong>
          <span className="sub">{f.size < 1024 ? '1 KB 미만' : `${Math.round(f.size / 1024)} KB`}</span>
          <span className="spacer" />
          <button
            disabled={busy}
            onClick={() => setFiles((prev) => prev.filter((x) => x !== f))}
          >
            제외
          </button>
        </div>
      ))}
      <div className="actions">
        <span className="spacer" />
        <button
          className="primary"
          disabled={!files.length || busy}
          onClick={onNext}
        >
          열 선택으로 →
        </button>
      </div>
    </section>
  )
}
