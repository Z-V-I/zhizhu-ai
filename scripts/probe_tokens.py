from app import mg
mg.connect()
c = mg.col("messages")
print("count", c.count_documents({}))
print("assistant count", c.count_documents({"isCreatedByUser": {"$ne": True}}))
for d in c.find({"isCreatedByUser": {"$ne": True}}).sort("createdAt", -1).limit(3):
    print({k: (str(v)[:40] if not isinstance(v, (int, float)) else v) for k, v in d.items() if k in ("model","endpoint","tokenCount","promptTokens","completionTokens","createdAt","isCreatedByUser","spec")})
print("has tokenCount>0:", c.count_documents({"tokenCount": {"$gt": 0}}))
print("has promptTokens:", c.count_documents({"promptTokens": {"$gt": 0}}))
# 聚合里 $tokenCount 为字符串? 看类型
for d in c.find({"tokenCount": {"$exists": True}}).limit(3):
    print("tokenCount type", type(d.get("tokenCount")), d.get("tokenCount"))
