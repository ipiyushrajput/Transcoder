import { describe, expect, it } from 'vitest'
import { allInputs, describeCheck, inputProblem, inputsFrom, inputsPayload, newInput, NO_MORE_INPUTS, type LiveInput } from './inputs'

const first = { channel_name: 'c', input_url: 'https://a/1.m3u8', input_type: 'HLS', loop_input: false }
const cam: LiveInput = { id: 'b', name: 'Camera 2', url: 'srt://h:1', type: 'SRT', loop: false }

describe('channel inputs in the form', () => {
  it('sends nothing extra for one input', () => {
    expect(inputsPayload(first, NO_MORE_INPUTS)).toEqual({})
  })
  it('sends the list, and the default one as the channel input', () => {
    const more = { ...NO_MORE_INPUTS, firstName: 'Camera 1', items: [cam], defaultId: 'b', autoSwitch: true }
    expect(inputsPayload(first, more)).toMatchObject({
      default_input: 'b', auto_switch: true, input_url: 'srt://h:1', input_type: 'SRT', loop_input: false,
      inputs: [{ id: 'main', name: 'Camera 1', url: first.input_url }, cam],
    })
  })
  it('comes back the same way from a stored job', () => {
    const more = { ...NO_MORE_INPUTS, firstName: 'Camera 1', items: [cam], defaultId: 'b', autoSwitch: true }
    const back = inputsFrom(inputsPayload(first, more))!
    expect(back.more).toEqual(more)
    expect(allInputs({ ...first, ...back.first }, back.more)).toEqual(allInputs(first, more))
    expect(inputsFrom({})).toBeNull()
    expect(inputsFrom({ inputs: [cam] })).toBeNull()
  })
})

it('names and checks inputs', () => {
  expect(newInput(['Camera', 'input 3']).name).toBe('Input 4')
  expect(inputProblem(cam, [cam])).toBe('')
  expect(inputProblem({ ...cam, id: 'c', name: 'camera 2 ' }, [cam])).toMatch('Another input')
  expect(inputProblem({ ...cam, url: ' ' }, [])).toMatch('URL')
  expect(inputProblem({ ...cam, name: '' }, [])).toMatch('name')
  expect(describeCheck({ ok: true, message: '', width: 640, height: 360, fps: 50, codec: 'h264', has_audio: false })).toBe('640×360 · 50 fps · h264 · no sound')
})
