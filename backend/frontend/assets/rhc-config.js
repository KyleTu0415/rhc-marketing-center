/* ===== 新闻偏好 · 浏览器本地配置 =====
 * 邮件内容生成规则已改存飞书系统配置。这里只剩门户资讯还在读的新闻偏好。
 */
(function(){
  var STORAGE_KEY='rhc_rules_config_v1';

  var DEFAULT_CONFIG={
    news:{
      label:'新闻偏好',
      categories:['industry','market','competitor','product'],
      focusKeywords:'',
      blockKeywords:'',
      pageSize:12,
      sortBy:'date'
    }
  };

  function deepClone(o){return JSON.parse(JSON.stringify(o))}
  function deepMerge(base,over){
    if(!over||typeof over!=='object')return base;
    Object.keys(over).forEach(function(k){
      if(base[k]&&typeof base[k]==='object'&&!Array.isArray(base[k])&&over[k]&&typeof over[k]==='object'&&!Array.isArray(over[k])){
        deepMerge(base[k],over[k]);
      }else if(over[k]!==undefined&&over[k]!==null){
        base[k]=over[k];
      }
    });
    return base;
  }
  function getConfig(){
    var cfg=deepClone(DEFAULT_CONFIG);
    try{
      var saved=JSON.parse(localStorage.getItem(STORAGE_KEY)||'null');
      if(saved)deepMerge(cfg,saved);
    }catch(e){/* 解析失败用默认 */}
    return cfg;
  }
  function saveConfig(cfg){
    localStorage.setItem(STORAGE_KEY,JSON.stringify(cfg));
  }
  function resetConfig(){
    localStorage.removeItem(STORAGE_KEY);
  }

  window.RHC_CONFIG={
    get:getConfig,
    save:saveConfig,
    reset:resetConfig,
    DEFAULT:DEFAULT_CONFIG,
    KEY:STORAGE_KEY
  };
})();
