import subprocess
from classify.monitor import usage

# Policy format (team guide 4.2):
#   policy["interface"]  policy["classes"] (dict, file order)
#   policy["clients"] (list of {ip, limit_mbps})
#   policy["rules"] (list of {class, proto, port, ip})
# Mark = 0xcnn  (c = class number, nn = client number), for example 0x102


def makeMark(classNumber,clientNumber):
    # always hex with the 0x prefix
    return "0x"+str(classNumber)+"%02d"%clientNumber


def getClassNumbers(policy):
    # realtime=1, bulk=2 ... in file order
    classNumbers={}
    number=1
    for className in policy["classes"]:
        classNumbers[className]=number
        number=number+1
    return classNumbers


def portMatch(protocol,direction,port):
    # the protocol and port part of a rule
    if port is None:
        if protocol=="any":
            return ""
        return "meta l4proto "+protocol
    return f"{protocol} {direction} {port}"


def buildMarkingRules(policy):
    rules=[]
    classNumbers=getClassNumbers(policy)

    clientIPs=[]
    for client in policy["clients"]:
        clientIPs.append(client["ip"])

    for trafficRule in policy["rules"]:
        classNumber=classNumbers[trafficRule["class"]]
        protocol=trafficRule.get("proto","any")
        port=trafficRule.get("port")
        ruleIP=trafficRule.get("ip")

        # protocol any with a port needs a tcp rule and a udp rule
        if protocol=="any" and port is not None:
            protocols=["tcp","udp"]
        else:
            protocols=[protocol]

        for clientNumber,client in enumerate(policy["clients"],start=1):
            clientIP=client["ip"]
            mark=makeMark(classNumber,clientNumber)

            if ruleIP is None or ruleIP==clientIP:
                # download goes TO the client, upload comes FROM the client
                downAddress=f"ip daddr {clientIP}"
                upAddress=f"ip saddr {clientIP}"
            elif ruleIP in clientIPs:
                # this rule is for another client
                continue
            else:
                # ruleIP is a remote address
                downAddress=f"ip saddr {ruleIP} ip daddr {clientIP}"
                upAddress=f"ip saddr {clientIP} ip daddr {ruleIP}"

            for p in protocols:
                # "meta mark 0" means: only mark packets that have no mark yet
                # (so the first rule in the file wins)
                downRule=f"{downAddress} {portMatch(p,'sport',port)} meta mark 0 meta mark set {mark}"
                upRule=f"{upAddress} {portMatch(p,'dport',port)} meta mark 0 meta mark set {mark}"
                rules.append(f"add rule ip shaper mark_pkts {downRule}")
                rules.append(f"add rule ip shaper mark_pkts {upRule}")

    return rules


def buildAccountingRules(policy):
    rules=[]
    interface=policy["interface"]
    classNumbers=getClassNumbers(policy)

    # one counter for each client
    for client in policy["clients"]:
        clientIP=client["ip"]
        rules.append(f"add rule ip shaper acct ip daddr {clientIP} counter")

    # one counter for each leaf (class + client)
    # oifname = only count packets going out to the clients, so the upload
    # packets (which also have a mark) are not counted
    for className in policy["classes"]:
        for clientNumber,client in enumerate(policy["clients"],start=1):
            mark=makeMark(classNumbers[className],clientNumber)
            rules.append(f'add rule ip shaper acct oifname "{interface}" meta mark {mark} counter')

    # counter for the default class (packets with no mark)
    rules.append(f'add rule ip shaper acct oifname "{interface}" meta mark 0 counter')

    return rules


def checkRules(policy):
    # returns an error message, or None if all rules are fine
    for trafficRule in policy["rules"]:
        if trafficRule.get("class") not in policy["classes"]:
            return "rule uses an unknown class: "+str(trafficRule.get("class"))
        if trafficRule.get("proto","any") not in ["tcp","udp","any"]:
            return "rule has an invalid proto: "+str(trafficRule.get("proto"))
        if trafficRule.get("ip") is None and trafficRule.get("port") is None:
            return "rule needs at least an ip or a port"
    return None


def apply_rules(policy):
    error=checkRules(policy)
    if error is not None:
        print("Invalid rule:",error)
        return False

    # add + delete first, so the delete works even if the table does not exist
    ruleset="""add table ip shaper
delete table ip shaper
add table ip shaper
add chain ip shaper mark_pkts { type filter hook forward priority -150; policy accept; }
add chain ip shaper acct { type filter hook forward priority 0; policy accept; }
"""
    markingRules=buildMarkingRules(policy)
    accountingRules=buildAccountingRules(policy)
    ruleset=ruleset+"\n".join(markingRules)+"\n"
    ruleset=ruleset+"\n".join(accountingRules)+"\n"

    # everything is loaded in one go
    result=subprocess.run(["nft","-f","-"],input=ruleset,capture_output=True,text=True)

    if result.returncode!=0:
        print("Failed to apply nftables rules:",result.stderr)
        return False

    # tell usage.py about the clients, classes and marks (this also resets it,
    # because the counters start from 0 again)
    clientIPs=[]
    for client in policy["clients"]:
        clientIPs.append(client["ip"])
    classNames=[]
    markToClass={}
    for classNumber,className in enumerate(policy["classes"],start=1):
        classNames.append(className)
        for clientNumber,client in enumerate(policy["clients"],start=1):
            mark=int(makeMark(classNumber,clientNumber),16)
            markToClass[mark]=className
    usage.set_layout(clientIPs,classNames,markToClass)

    print("nftables rules applied successfully!")
    return True


def cleanup():
    result=subprocess.run(["nft","delete","table","ip","shaper"],capture_output=True,text=True)
    if result.returncode!=0:
        print("Cleanup failed:",result.stderr)
        return False
    usage.reset_usage()
    print("nftables table deleted successfully!")
    return True
