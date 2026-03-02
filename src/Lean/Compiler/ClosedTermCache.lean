/-
Copyright (c) 2019 Microsoft Corporation. All rights reserved.
Released under Apache 2.0 license as described in the file LICENSE.
Authors: Leonardo de Moura
-/
module

prelude
public import Lean.EnvExtension

public section

namespace Lean

structure ClosedTermCache where
  map        : PHashMap Expr Name := {}
  constNames : NameSet := {}
  deriving Inhabited

structure ClosedTermCacheEntry where
  key : Expr
  declName : Name
  deriving Inhabited

private def addClosedTermEntry (s : ClosedTermCache) (e : ClosedTermCacheEntry) : ClosedTermCache :=
  { s with map := s.map.insert e.key e.declName, constNames := s.constNames.insert e.declName }

builtin_initialize closedTermCacheExt : SimplePersistentEnvExtension ClosedTermCacheEntry ClosedTermCache ←
  registerSimplePersistentEnvExtension {
    addEntryFn    := addClosedTermEntry
    addImportedFn := fun es => mkStateFromImportedEntries addClosedTermEntry {} es
    exportEntriesFnEx? := some fun _ _ entries _ =>
      entries.toArray
    asyncMode     := .sync
    replay?       := some <| SimplePersistentEnvExtension.replayOfFilter
      (!·.map.contains ·.key) addClosedTermEntry
  }

def cacheClosedTermName (env : Environment) (e : Expr) (n : Name) : Environment :=
  closedTermCacheExt.addEntry env { key := e, declName := n }

def getClosedTermName? (env : Environment) (e : Expr) : Option Name :=
  (closedTermCacheExt.getState env).map.find? e

def isClosedTermName (env : Environment) (n : Name) : Bool :=
  (closedTermCacheExt.getState env).constNames.contains n

end Lean
