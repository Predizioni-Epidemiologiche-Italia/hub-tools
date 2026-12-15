import os
import re
import json
import sys
import requests
import hmac
import hashlib



class BodyDigestSignature(object):
    def __init__(self, secret, header='x-hub-signature-256', algorithm=hashlib.sha256):
        self.secret = secret
        self.header = header
        self.algorithm = algorithm

    def __call__(self, request):
        print("Calling call")
        body = request.body

        print ("Body: {}".format(body))

        if not isinstance(body, bytes):  
            body = body.encode('utf-8')  

        signature = hmac.new(self.secret.encode('utf-8'), body, digestmod=self.algorithm)
        hex_sig = signature.hexdigest()
        request.headers[self.header] = hex_sig
        #request.headers[self.header] = signature.hexdigest()
        return request



class Sender () :
  def __init__(self, webhook_url):
    
    self.webhook_url = webhook_url


  def send (self, payload, secret, timeout=None):
    # send POST request 
    print (f"### sending to: \n{self.webhook_url}\n")
    options = {} if timeout is None else {'timeout': timeout}
    r = requests.post(self.webhook_url, data=payload, auth=BodyDigestSignature(secret), **options)

    return r



def handleResponseOk(j_response):
    print ("Handling successful response")
    # JsonResponse({'status': 'success', 'message': 'Import completed'}, status=http.client.OK)

    for key in j_response:
      print (f"Key {key} -> data: {j_response[key]}")

    res = {}
    res["status"] = 'success'
    res["message"] = j_response["message"]
    res["failed_ingestions"] = "NA"

    return res

def handleServerError():
    print ("Handling server error")
    res = {}
    res["status"] = "error"
    res["message"] = "Server Error"
    res["failed_ingestions"] = "NA"
    
    return res


def handleResponseError(http_code, j_response):
    print ("Handling error response")

    res = {}
    res["status"] = j_response["status"]
    res["message"] = j_response["message"]
    
    

    if http_code == 400:    
        # Bad request
        #'status': 'error', 'message': 'Invalid input JSON'
        print ("Bad request")
        res["failed_ingestions"] = "NA"


    elif http_code == 401:
        # Unauthorized
        #'status': 'error', 'message': 'Signature authentication failed'
        print("Unauthorised")
        res["failed_ingestions"] = "NA"
       


    elif http_code == 500:

        print(f"Internal Server Error: {j_response['message']}")
        res["failed_ingestions"] = "NA" if j_response["status"] == "error" else j_response["failed_ingestions"]

    else:
       print("Unknown Error")
       res["status"] = "error"
       res["message"] = "Unknown Error occured"
       res["failed_ingestions"] = "NA"




    for key in j_response:
        print (f"Key {key} -> data: {j_response[key]}")

    return res



def handleResponse (response):

    http_code = response.status_code

    if not response.headers["content-type"].strip().startswith("application/json"):
        print (f'Handling not json response: {response.headers["content-type"]}')
        return handleServerError()
    elif http_code == 200:
        return handleResponseOk(response.json())
    else:
        return handleResponseError(http_code, response.json())


def handlePipelineResponse(response, queued_data, data_type):
    """Validate cleanup instructions only for opt-in orchestrated uploads."""
    try:
        reply = response.json()
        if not isinstance(reply, dict):
            return handleServerError()
        reply.setdefault('message', '')
        if response.status_code == 200 and reply.get('status') == 'success':
            return handleResponseOk(reply)
        if response.status_code == 500 and reply.get('status') == 'failure':
            if data_type == 'surveillance':
                groups = queued_data['targets']
            elif data_type == 'influmeter':
                groups = [queued_data]
            else:
                groups = [model for models in queued_data.values() for model in models]
            paths = {path for group in groups for path in group['changes']}
            failed = reply.get('failed_ingestions')
            if (isinstance(failed, list) and failed and
                    all(isinstance(path, str) for path in failed) and set(failed) <= paths):
                return handleResponseError(response.status_code, reply)
    except (ValueError, KeyError, TypeError):
        pass
    return handleServerError()


#
def run ():
    
    # get env parameters
    env_file = os.getenv('GITHUB_OUTPUT')
    json_data = os.getenv("data")
    data_type = os.getenv("data_type")
    pipeline_strict = os.getenv('PIPELINE_STRICT', '').lower() == 'true'
    wh_secret = os.getenv("webhook_secret")
    # season = os.getenv("season")

    
    wh_url = os.getenv("webhook_url") + (
        "forecast/" if data_type == "forecast"
        else "influmeter/" if data_type == "influmeter"
        else "surveillance/"
    )    
    # wh_url = os.getenv("webhook_url") + ("forecast/" if data_type == 'forecast' else "surveillance/" )
        
    jdata = json.loads(json_data)

    # Empty import queues are normal after a successful previous run.
    if pipeline_strict and (jdata == {} or (
            data_type == 'surveillance' and jdata.get('targets') == []) or (
            data_type == 'influmeter' and jdata.get('changes') == [])):
        with open(env_file, 'a') as outenv:
            outenv.write('run_results={"status": "skipped", "message": "No pending imports"}\n')
        return
    
    if wh_url is None or wh_secret is None or not jdata:
        print(f"invalid request. Skip")
            
        run_results = {}
        run_results["status"] = "invalid"
        
        with open(env_file, "a") as outenv:
            outenv.write (f"run_results={json.dumps(run_results)}")
    
        return
        
    
    jpayload = {}
    
    if data_type == 'forecast':
        jpayload["forecasts"] = jdata
    elif data_type == 'surveillance':
        jpayload["season"] = jdata["season"]
        jpayload["targets"] = jdata["targets"]
    elif data_type == 'influmeter':
        jpayload["influmeter_data"] = jdata["changes"]
        # jpayload = jdata
    else:
        print (f'Unsupported submission datatype: {data_type}')
        exit(1)

    print (f"### sending: \n{jpayload}\n")
    print (f"### sending to: \n{wh_url}\n")
    
    
    
    
    sender_obj = Sender (wh_url)
    if pipeline_strict:
        try:
            response = sender_obj.send(json.dumps(jpayload), wh_secret, timeout=(10, 600))
            run_results = handlePipelineResponse(response, jdata, data_type)
        except requests.RequestException:
            # Do not retry: a timeout can happen after a server import completed.
            run_results = handleServerError()
    else:
        response = sender_obj.send(json.dumps(jpayload), wh_secret)
        run_results = handleResponse(response)


    with open(env_file, "a") as outenv:
        print(f"Writing to out: validate: {run_results}")
        outenv.write (f"run_results={json.dumps(run_results)}\n")


if __name__ == "__main__":
    print ("### Testing WebHook tool script")
    run()
