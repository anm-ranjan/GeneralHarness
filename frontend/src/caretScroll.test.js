import assert from 'node:assert/strict'
import test from 'node:test'

import { scrollTopForCaret } from './caretScroll.js'

const box = { lineHeight: 24, clientHeight: 120, padTop: 12, padBottom: 12 }

test('a caret below the visible area scrolls down to show its line', () => {
  // Line at 204 (the ninth) ends at 228, plus padding 240; 120 visible.
  assert.equal(scrollTopForCaret({ ...box, caretTop: 204, scrollTop: 0 }), 120)
})

test('a caret above the visible area scrolls up to it', () => {
  assert.equal(scrollTopForCaret({ ...box, caretTop: 36, scrollTop: 100 }), 24)
  assert.equal(scrollTopForCaret({ ...box, caretTop: 12, scrollTop: 100 }), 0)
})

test('a caret already in view leaves the scroll alone', () => {
  assert.equal(scrollTopForCaret({ ...box, caretTop: 60, scrollTop: 24 }), 24)
})
