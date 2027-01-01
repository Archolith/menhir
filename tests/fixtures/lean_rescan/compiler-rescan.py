from pathlib import Path
import os,subprocess,sys,hashlib
base=Path(sys.argv[1]).resolve()
original=Path(sys.argv[2]).resolve()
lean=Path(sys.argv[3]).resolve()
base.mkdir()
os.chdir(base)
os.environ['LEAN_PATH']=str(base)
for name in ['Base','Caller','Target']:
 Path(name+'.lean').write_bytes((original/(name+'.lean')).read_bytes())
Path('Check.lean').write_text("""import Caller
import Lean
open Lean
run_cmd do
  let env ← getEnv
  for (n, info) in env.constants.toList do
    let .thmInfo t := info | continue
    let some i := env.getModuleIdxFor? n | continue
    let owner := env.header.moduleNames[i.toNat]!
    if owner != `Base && owner != `Target && owner != `Caller then continue
    IO.println s!"{owner} {n} {t.value.getUsedConstants}"
""",encoding='utf8')
def compile_module(name):
 subprocess.run([lean,'-o',name+'.olean',name+'.lean'],check=True)
compile_module('Base')
for phase in ['before','after']:
 if phase=='after':
  p=Path('Target.lean');p.write_text(p.read_text().replace(':= left',':= right'))
 print(phase,hashlib.sha256(Path('Target.lean').read_bytes()).hexdigest())
 for name in ['Target','Caller']:compile_module(name)
 print(subprocess.check_output([lean,'Check.lean'],encoding='utf8'))
