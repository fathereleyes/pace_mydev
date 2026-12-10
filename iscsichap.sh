#!/bin/bash
# QSD5.323 (test 653): iSCSI CHAP on the owner node. The secret is never on a command line, in a log or in etcd here:
#  store <pool> <volume> <chappas>
#     chappas chapE_<base64url> (the encrypted form fapi sends): kept root-only in /<pool>/.chap.<volume> (mode 600, it moves with
#     the pool); prints CHAPset. CHAPset: kept as it is (prints CHAPset, or NoCHAP when the file is missing). Anything else
#     (NoCHAP, the old built-in value of every LUN made before QSD5.323): no CHAP, the file is removed; prints NoCHAP.
#  apply <pool> <volume> <ipaddr> <chapuser> <chappas> <initiator[,initiator...]>
#     CHAP on: every listed ACL of the address's target gets the CHAP user/secret and the target portal group requires CHAP
#     (authentication=1, generate_node_acls=0). CHAP off: the listed ACLs' credentials are cleared, authentication=0.
#     The tpg-level credentials (the old built-in pair) are always cleared. Written straight to configfs with the shell's own
#     printf (targetcli logs every command line in /root/.targetcli/log.txt). The caller runs targetcli saveconfig.
# All LUNs of one address share tpg1 (one authentication switch): fapi refuses mixing CHAP and no-CHAP LUNs on one address.
cmd=$1; pool=$2; vol=$3
f=/$pool/.chap.$vol
case $cmd in
 store)
  chappas=$4
  case $chappas in
   chapE_*) ( umask 077; printf '%s\n' "$chappas" > $f.new && chmod 600 $f.new && mv -f $f.new $f ) && echo CHAPset || echo NoCHAP ;;
   CHAPset) [ -s $f ] && echo CHAPset || echo NoCHAP ;;
   *) rm -f $f; echo NoCHAP ;;
  esac
  ;;
 apply)
  ipaddr=$4; chapuser=$5; chappas=$6; inis=$7
  tgt=iqn.2016-03.com.`echo $ipaddr | sed 's/\.//g'`:data
  tpg=/sys/kernel/config/target/iscsi/$tgt/tpgt_1
  [ -d $tpg ] || { echo "iscsichap: no target portal group $tgt"; exit 1; }
  enc=''
  case $chappas in
   chapE_*) enc=$chappas ;;
   CHAPset) enc=`cat $f 2>/dev/null` ;;
  esac
  for a in userid password; do [ -e $tpg/auth/$a ] && printf '%s' NULL > $tpg/auth/$a 2>/dev/null; done
  if [ -n "$enc" ]
  then
   b64=`printf '%s' "${enc#chapE_}" | tr '_-' '/+'`
   while [ $(( ${#b64} % 4 )) -ne 0 ]; do b64="$b64="; done
   secret=`printf '%s\n' "$b64" | TSCHAPK='#skMe22chap' openssl enc -d -aes-256-ctr -pbkdf2 -base64 -A -pass env:TSCHAPK 2>/dev/null`
   rc=0
   if [ ${#secret} -lt 12 ] || [ ${#secret} -gt 16 ]; then
    # fail closed: CHAP is required and nobody can log in until the LUN gets a good secret again
    echo "iscsichap: the CHAP secret of $pool/$vol could not be read: CHAP required, no credential set"
    secret=''; rc=2
   fi
   for i in `echo $inis | sed 's/,/ /g'`
   do
    acl=$tpg/acls/$i
    [ -d $acl ] || continue
    if [ -n "$secret" ]; then
     printf '%s' "$chapuser" > $acl/auth/userid
     printf '%s' "$secret" > $acl/auth/password
    else
     printf '%s' NULL > $acl/auth/userid; printf '%s' NULL > $acl/auth/password
    fi
   done
   secret=''
   printf '%s' 0 > $tpg/attrib/generate_node_acls
   printf '%s' 1 > $tpg/attrib/authentication
   echo "iscsichap: $tgt CHAP required (user $chapuser) for $inis"
  else
   for i in `echo $inis | sed 's/,/ /g'`
   do
    acl=$tpg/acls/$i
    [ -d $acl ] || continue
    printf '%s' NULL > $acl/auth/userid; printf '%s' NULL > $acl/auth/password
   done
   printf '%s' 0 > $tpg/attrib/authentication
   echo "iscsichap: $tgt no CHAP for $inis"
   rc=0
  fi
  [ -f /root/.targetcli/log.txt ] && chmod 600 /root/.targetcli/log.txt
  exit $rc
  ;;
 *) echo "usage: iscsichap.sh store <pool> <volume> <chappas> | apply <pool> <volume> <ipaddr> <chapuser> <chappas> <initiators>"; exit 1 ;;
esac
