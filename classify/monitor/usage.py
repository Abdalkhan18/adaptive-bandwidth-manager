import subprocess
import json
import time

# set by nft.apply_rules() through set_layout()
clientList=[]        # client ips
classNames=[]        # class names in file order
markToClass={}       # for example {257: "realtime", 513: "bulk"}

previousClientBytes={}
previousClassBytes={}
previousClientTime=None
previousClassTime=None
clientUsageHistory={}
classUsageHistory={}


def set_layout(clients,classes,marks):
    global clientList,classNames,markToClass
    clientList=clients
    classNames=classes
    markToClass=marks
    reset_usage()


def readCounters():
    result=subprocess.run(["nft","-j","list","table","ip","shaper"],capture_output=True,text=True)

    if result.returncode!=0:
        print("Error reading nftables:",result.stderr)
        return None,None
    try:
        data=json.loads(result.stdout)
    except json.JSONDecodeError:
        print("Error: Invalid JSON returned by nftables")
        return None,None
    clientBytes={}
    markBytes={}

    for item in data["nftables"]:
        if "rule" not in item:
            continue
        rule=item["rule"]
        if rule["chain"]!="acct":
            continue
        clientIP=None
        mark=None
        byteCount=None

        for expression in rule["expr"]:

            if "match" in expression:
                match=expression["match"]
                left=match["left"]
                right=match["right"]

                if "payload" in left:
                    payload=left["payload"]
                    if payload.get("field")=="daddr":
                        clientIP=right
                elif "meta" in left:
                    if left["meta"].get("key")=="mark":
                        # nft gives a number, but also accept a string like "0x101"
                        if isinstance(right,str):
                            right=int(right,0)
                        mark=right

            if "counter" in expression:
                byteCount=expression["counter"]["bytes"]

        if byteCount is not None:
            if clientIP is not None:
                clientBytes[clientIP]=byteCount
            elif mark is not None:
                markBytes[mark]=byteCount
    return clientBytes, markBytes


def calculateRates(currentBytes,previousBytes,elapsed,history):
    usage={}

    for key,current in currentBytes.items():
        # first reading: nothing to compare with, so the rate is 0
        # (do not save it in the history, or the next average is too low)
        if key not in previousBytes or elapsed<=0:
            usage[key]=0
            continue

        difference=current-previousBytes[key]
        # Handle counters that have been reset
        if difference<0:
            difference=current
        rate=difference*8/elapsed/1000000

        if key not in history:
            history[key]=[]
        history[key].append(rate)
        # Keep only the last two readings
        history[key]=history[key][-2:]
        usage[key]=sum(history[key])/len(history[key])

    return usage


def get_usage():
    global previousClientBytes,previousClientTime
    global clientUsageHistory

    clientBytes,markBytes=readCounters()
    if clientBytes is None:
        return {}
    currentTime=time.time()
    if previousClientTime is None:
        elapsed=0
    else:
        elapsed=currentTime-previousClientTime
    rates=calculateRates(clientBytes,previousClientBytes,elapsed,clientUsageHistory)
    previousClientBytes=clientBytes
    previousClientTime=currentTime

    # one entry for every client, for example {"10.0.0.2": 4.2}
    usage={}
    for ip in clientList:
        usage[ip]=round(rates.get(ip,0),2)
    return usage


def get_class_usage():
    global previousClassBytes,previousClassTime
    global classUsageHistory

    clientBytes,markBytes=readCounters()
    if markBytes is None:
        return {}
    currentTime=time.time()
    if previousClassTime is None:
        elapsed=0
    else:
        elapsed=currentTime-previousClassTime
    leafUsage=calculateRates(markBytes,previousClassBytes,elapsed,classUsageHistory)
    previousClassBytes=markBytes
    previousClassTime=currentTime

    # class usage=sum of its leaves (one leaf for each client)
    classUsage={}
    for className in classNames:
        classUsage[className]=0
    for mark,className in markToClass.items():
        classUsage[className]=classUsage[className]+leafUsage.get(mark,0)
    # packets with mark 0 are the default class
    classUsage["default"]=leafUsage.get(0,0)

    for className in classUsage:
        classUsage[className]=round(classUsage[className],2)
    return classUsage


def reset_usage():
    global previousClientBytes,previousClassBytes
    global previousClientTime,previousClassTime
    global clientUsageHistory,classUsageHistory

    previousClientBytes={}
    previousClassBytes={}
    previousClientTime=None
    previousClassTime=None
    clientUsageHistory={}
    classUsageHistory={}
