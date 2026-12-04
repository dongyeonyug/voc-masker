import { useEffect, useRef } from 'react'

const FOCUSABLE =
  'button:not([disabled]), a[href], select:not([disabled]), input:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'

// 대화창이 열려 있는 동안 Tab 이 창 밖으로 나가지 않게 하고,
// Esc 로 닫으며, 닫히면 창을 연 버튼으로 포커스를 돌려준다.
export default function useDialogFocus(ref, onClose) {
  const closeRef = useRef(onClose)
  closeRef.current = onClose
  useEffect(() => {
    const opener = document.activeElement
    ref.current?.focus()
    const key = (e) => {
      if (e.key === 'Escape') {
        closeRef.current()
        return
      }
      if (e.key !== 'Tab' || !ref.current) return
      const nodes = [...ref.current.querySelectorAll(FOCUSABLE)].filter(
        (n) => n.offsetParent !== null,
      )
      if (!nodes.length) {
        e.preventDefault()
        return
      }
      const first = nodes[0],
        last = nodes[nodes.length - 1],
        active = document.activeElement
      if (!ref.current.contains(active)) {
        e.preventDefault()
        first.focus()
      } else if (e.shiftKey && (active === first || active === ref.current)) {
        e.preventDefault()
        last.focus()
      } else if (!e.shiftKey && active === last) {
        e.preventDefault()
        first.focus()
      }
    }
    document.addEventListener('keydown', key)
    return () => {
      document.removeEventListener('keydown', key)
      if (opener && document.contains(opener)) opener.focus()
    }
  }, [ref])
}
