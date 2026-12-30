import Lean
import Lean.Util.FoldConsts

open Lean

/- For source-built modules only. Inspect declarations as data, without
   importing any project code. Report extensions separately for review. -/
structure Request where
  path : System.FilePath
  imports : Array String
  deriving FromJson

@[noinline] private def inspectSource (req : Request) (regions : IO.Ref (Array CompactedRegion)) : IO Json := do
  let paths := if ← (req.path.addExtension "private").pathExists then
    #[req.path, req.path.addExtension "server", req.path.addExtension "private"] else #[req.path]
  let parts ← readModuleDataParts paths
  regions.modify (· ++ parts.map (·.2))
  let some (data, _) := parts.back? | throw <| IO.userError "empty module"
  let expected := (req.imports.push "Init").toList.eraseDups
  let actual := data.imports.map (·.module.toString) |>.toList.eraseDups
  unless actual.all expected.contains && expected.all actual.contains do
    throw <| IO.userError s!"unexpected imports {actual}, expected {expected}"
  let mut exts := #[]
  for (name, entries) in data.entries do
    unless entries.isEmpty do exts := exts.push name.toString
  let mut issues : Array String := #[]
  for c in data.constants do
    if c matches .axiomInfo _ then issues := issues.push s!"axiom {c.name}"
    for dep in c.getUsedConstantsAsSet do
      if (dep.toString.splitOn ".").any (#["sorryAx", "ofReduceBool", "ofReduceNat",
          "reduceBool", "reduceNat", "native_decide", "bv_decide"].contains ·) then
        issues := issues.push s!"{c.name} uses {dep}"
  return Json.mkObj [("path", toJson req.path.toString), ("extensions", toJson exts), ("issues", toJson issues)]

@[noinline] private unsafe def release (regions : IO.Ref (Array CompactedRegion)) : IO Unit := do
  let mapped ← regions.get
  regions.set #[]
  for region in mapped.reverse do region.free

def main (args : List String) : IO Unit := do
  let [path] := args | throw <| IO.userError "expected request file"
  let requests : Array Request ← IO.ofExcept <| fromJson? (← IO.ofExcept <| Json.parse (← IO.FS.readFile path))
  for req in requests do
    let regions ← IO.mkRef #[]
    try
      let result ← inspectSource req regions
      IO.println result.compress
    finally
      unsafe release regions
