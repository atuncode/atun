import pytest

from atun.code.languages import available, get_lang
from atun.core.script import run_code

HELLO = {
    "c": '#include <stdio.h>\nint main(void){puts("hi");return 0;}\n',
    "cpp": '#include <iostream>\nint main(){std::cout<<"hi\\n";}\n',
    "go": 'package main\nimport "fmt"\nfunc main(){fmt.Println("hi")}\n',
    "rust": 'fn main(){println!("hi");}\n',
    "bash": 'echo hi\n',
    "javascript": 'console.log("hi")\n',
    "ruby": 'puts "hi"\n',
    "php": '<?php echo "hi\\n";\n',
    "python": 'print("hi")\n',
    "perl": 'print "hi\\n";\n',
    "java": 'public class Main{public static void main(String[] a){System.out.println("hi");}}\n',
}


@pytest.mark.parametrize("name", sorted(HELLO))
def test_hello(name):
    if name not in available():
        pytest.skip(f"{name} toolchain not installed")
    r = run_code(HELLO[name], name)
    assert r["ok"], f"phase={r['phase']} exit_code={r['exit_code']} stderr={r['stderr']!r} stdout={r['stdout']!r}"
    assert r["stdout"].strip() == "hi"


def test_c_compile_error_reports_build_phase():
    r = run_code("int main(){ return x; }", "c")
    assert not r["ok"] and r["phase"] == "build" and "x" in r["stderr"]


def test_aliases():
    assert get_lang("c++").name == "cpp" and get_lang("js").name == "javascript"
