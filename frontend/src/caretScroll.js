// Keep a textarea's caret in view. Resizing the composer (height 'auto', then
// its content height) resets its scroll position, and edits made in code
// (list continuation, formatting) never scroll to the caret on their own.

/** The scrollTop that shows a caret line [caretTop, caretTop + lineHeight), or `scrollTop` when it already shows. */
export function scrollTopForCaret({ caretTop, lineHeight, scrollTop, clientHeight, padTop = 0, padBottom = 0 }) {
  if (caretTop - padTop < scrollTop) return Math.max(0, caretTop - padTop)
  const bottom = caretTop + lineHeight + padBottom
  if (bottom > scrollTop + clientHeight) return bottom - clientHeight
  return scrollTop
}

const COPIED = [
  'boxSizing', 'fontFamily', 'fontSize', 'fontWeight', 'fontStyle', 'letterSpacing', 'lineHeight',
  'textTransform', 'textIndent', 'tabSize', 'wordSpacing', 'whiteSpace', 'overflowWrap', 'wordBreak',
  'paddingTop', 'paddingRight', 'paddingBottom', 'paddingLeft',
]

/** Top of the caret line in the textarea's content, measured with a hidden copy of its text. */
function caretTop(el, style) {
  const mirror = document.createElement('div')
  for (const prop of COPIED) mirror.style[prop] = style[prop]
  Object.assign(mirror.style, {
    position: 'absolute', visibility: 'hidden', top: '0', left: '-9999px', height: 'auto',
    overflow: 'hidden', border: '0', width: `${el.clientWidth}px`, boxSizing: 'border-box',
    whiteSpace: 'pre-wrap', overflowWrap: style.overflowWrap || 'break-word',
  })
  mirror.textContent = el.value.slice(0, el.selectionEnd)
  const marker = document.createElement('span')
  marker.textContent = '​'
  mirror.appendChild(marker)
  document.body.appendChild(mirror)
  const top = marker.offsetTop
  mirror.remove()
  return top
}

export function keepCaretVisible(el) {
  if (!el || el.scrollHeight <= el.clientHeight || el.selectionEnd == null) return
  if (typeof document !== 'undefined' && document.activeElement !== el) return
  const style = window.getComputedStyle(el)
  const lineHeight = parseFloat(style.lineHeight) || parseFloat(style.fontSize) * 1.5 || 24
  el.scrollTop = scrollTopForCaret({
    caretTop: caretTop(el, style),
    lineHeight,
    scrollTop: el.scrollTop,
    clientHeight: el.clientHeight,
    padTop: parseFloat(style.paddingTop) || 0,
    padBottom: parseFloat(style.paddingBottom) || 0,
  })
}
