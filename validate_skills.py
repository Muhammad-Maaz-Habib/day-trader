"""Run installed skill tests in isolation with network and process creation blocked."""
import os
from pathlib import Path
import sys
import unittest

def offline(event,args):
    if event in {"socket.connect","socket.getaddrinfo","socket.gethostbyname","socket.sendto","subprocess.Popen","os.system"}:
        raise AssertionError("External action blocked in skill tests: "+event)

if __name__=="__main__":
    base=Path(__file__).resolve().parent
    sys.addaudithook(offline)
    os.environ.pop("SEC_USER_AGENT",None)
    os.chdir(base)
    sys.path.insert(0,str(base/"tests"))
    result=unittest.TextTestRunner().run(unittest.defaultTestLoader.discover(str(base/"tests")))
    raise SystemExit(not result.wasSuccessful())
