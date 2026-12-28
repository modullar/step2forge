---
name: read-step-file
description: Answer questions about a STEP (.step, .stp) CAD file from the file itself. Use when the user asks what parts an assembly has, how many of each, a part's size, volume, mass, holes, wall thickness or unit, or whether a model's solids are valid.
---

# Reading a STEP file

Answer from the step2forge tools, never from the file name or from memory.

1. Call `read_bill_of_materials` with the file's absolute path. If the user
   gave a relative path, resolve it against the working directory first.
   Every other tool takes its part names from this answer, exactly as written.
2. For a question about one part, call `read_part_geometry`. Call
   `list_features` only when the user needs individual holes, walls or faces,
   and `check_solids` only when the question is whether the model is sound.
3. Report numbers with their units. The unit is in each key's name (`_mm`,
   `_cm`, `_cm2`, `_cm3`, `_kg`).

## What to say, and what not to

- `null` means not measured. Say so; never report it as zero.
- Mass is `null` unless the file names a material step2forge knows. Do not
  estimate a mass from a material you guessed.
- State the length unit and how it was established (`unit_source`). If the
  sizes look 25.4 or 10 times off, say the header may declare the wrong unit
  and offer to read again with `basis`.
- A part repeated in an assembly is one `variant` with several `used_in`
  places. Several variants mean different parts share a name: say which.
- The thickness figures are estimates. Say "about" and name which one you used.
- step2forge finds holes, walls and the largest faces. It does not recognise
  pockets, slots, threads, chamfers, fillets or bends. If the user asks for
  one of these, say it is not recognised; do not infer it from other numbers.
- When a list comes back shorter than its `_total`, say how many rows were
  left out, or raise `max_rows` and read again.

## Where the file goes

Each tool's description says where the file is read. When it names a web
address, the file is uploaded there. Tell the user this before the first read
of a file they have not already agreed to send, and do not read files they
did not point you at.
