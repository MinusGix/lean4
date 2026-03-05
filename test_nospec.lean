import Init

def testForIn (xs : Array Nat) : IO Nat := do
  let mut sum := 0
  for x in xs do
    sum := sum + x
  return sum

def testMapM (xs : Array Nat) : IO (Array Nat) := do
  xs.mapM fun x => do
    return x + 1

def testFoldl (xs : Array Nat) : IO Nat := do
  xs.foldlM (fun acc x => do return acc + x) 0
